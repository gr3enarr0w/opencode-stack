# Reconcile the GitHub tracker against the default branch

## Opt in to post-merge audits for this OpenCode workflow

Nothing starts by default. Use a dedicated, empty mode-0700 state directory
outside the checkout. To enable the native read-only preview, set these in the
operator environment before launching the OpenCode configuration that includes
the `tracker-reconciliation` plugin:

- `OPENCODE_TRACKER_REPO`: exact GitHub `OWNER/REPO` to read.
- `OPENCODE_TRACKER_PROJECT`: absolute path to the approved project directory.
- `OPENCODE_TRACKER_STATE_DIR`: absolute path to the private state directory.

In the opted-in project, the plugin refreshes before work and after recognized
merge tool completions, and polls for external merges. A tool completion only
triggers a read; GitHub's merge record and fetched ancestry determine the
review target. Request a preview with a proposed issue title to check exact
matches. The preview refuses writes and does not treat overlap as completion.
Its visible summary includes automatic indirect-evidence leads and per-issue
criterion coverage read from the saved report, and shows an ambiguity guard
when ambiguous checklist mappings or ambiguous references are detected.

Alternatively, start the repo-scoped watcher in a separate terminal from a
trusted copy of this repo. Avoid running both against the same state directory;
concurrent runs fail fast on the state lock. The first run initializes a
disposable bare Git repository there. It does not install hooks, change
OpenCode permissions, or check out or execute the fetched project code.

```sh
python3 -I -B -c 'import sys; from pathlib import Path; Path(sys.argv[1]).mkdir(mode=0o700)' /absolute/private/project-tracker
python3 -E -B gateway/review_after_merge.py watch --repo OWNER/REPO \
  --state-dir /absolute/private/project-tracker
```

Use Python 3.9+, Git 2.31+, and authenticated `gh` with read-only access and
`gh api --paginate --slurp` support. Use trusted executables on `PATH`. Git
must also be able to read the repo over HTTPS without prompting. The watcher
ignores system and global Git configuration; for private repos it uses a
command-scoped `gh` credential helper for `https://github.com` with redirects
disabled. No helper is installed. The watcher and native preview discover
the target's actual default branch through GitHub. Stop the standalone
watcher with Ctrl-C.

The watcher polls GitHub (every 60 seconds by default, configurable with
`--interval`). Detection is not instantaneous, and it does not depend on who
merged the PR or whether OpenCode was running. Each PR gets its own audit at
GitHub's recorded merge SHA after ancestry is verified against the fetched
`main`. The first run audits all
reachable merged PRs, oldest first. After downtime, use the same command with
`catch-up` instead of `watch` for a one-shot run. Each completed report is
published immediately, even if a later merge in the same poll fails. The
watcher retries read or fetch failures on its next poll; `catch-up` exits
nonzero on failure. Repeated observations do not re-audit a saved PR, and the
watcher checks again even when the branch tip hasn't moved, in case GitHub's
PR inventory lagged behind the ref. Investigate a rewritten `main` rather
than resetting or reusing the old state for a different repo.

**In the user-led OpenCode session:** after each merge and before another
assignment, inspect the latest `status.json` and any unreviewed `pr-N.json`
reports under `/absolute/private/project-tracker/owner+repo`, using OpenCode's
read tool with user approval if needed. The user can also run the same command
with `summary` instead of `watch`. It reads local files only, lists saved
reports, and reports the timestamp and result of the last recorded attempt;
it is not a liveness check. If a merge is absent, wait for the next poll or
ask the user to run catch-up and verify the merge directly. Do not treat an
empty poll, concurrent-run error, or failed audit as tracker clearance. For
a fresh inventory or proposed-title lookup between merges, use the manual
merge queue below with its own state file.

Use the report as a starting point, not as completion evidence. Its
`main_sha` is the PR's audit target; `observed_main_sha` is the default branch
tip used to verify ancestry. Take up each merge separately: read [#19](https://github.com/gr3enarr0w/opencode-stack/issues/19), the
open tracker and relevant closed issues and PRs, inspect the implementation
at the recorded SHA, and review direct and indirect overlaps, including
overlaps with the next proposed assignment.
Tell the user what is verified, what remains and what planned work overlaps.
Record paths and observed results, distinguishing live, simulated, failed,
skipped and missing checks. Reuse evidence only where it still applies; do
not count drafts or a related merge alone as proof. The issue inventory is
live even in catch-up, not historical. The default workflow does not write to the tracker. Keep partial or uncertain
items open and bring proposed edits or conflicts to the user rather than
overwriting the tracker.

## Opt in to verified checklist and roadmap updates

Use this only with a disposable tracker until the write path is independently
verified. Enable `OPENCODE_TRACKER_RECONCILE=1` in the operator environment in
addition to the three settings above, or supply `--reconcile` to the standalone
watcher or `catch-up`. Existing preview, merge-wake and poll triggers continue
working; neither issue text nor a model tool argument can authorize writes.
The preview tool never applies its proposed changes. For a local read-only
preflight, use `catch-up --preview-reconciliation` with the same repo and state
arguments.

When `OPENCODE_TRACKER_RECONCILE=1`, `OPENCODE_TRACKER_REPO` matches `--repo`,
and `OPENCODE_TRACKER_STATE_DIR` names the existing private state root, a normal
[`reconcile_tracker.py --evidence`](#record-reviewed-evidence) acceptance report
automatically deposits its validated current review as an owner-only
`owner+repo/evidence-SHA.json` under that state root. It uses the same state
layout and `audit.lock` as the watcher. No second plan, copy or additional human
step is needed; the next watcher or catch-up cycle consumes that evidence.
Stale or foreign reviews, unsafe state directories, lock contention and a
conflicting existing file at the same SHA are refused. Identical replay is a
no-op, and existing evidence is never overwritten. The deposit only writes
private local state: unconfigured runs, `--proposed-title` and `--apply` do not
deposit, and the normal report still does not write to GitHub or infer
acceptance. Reconciliation derives scope from the unique landed PR at the
**current** default-branch tip, exact unique criterion text matching an
unchecked top-level `- [ ]` task, and the current open #19 snapshot.
Issue #19 must have one ordered pair of standalone
`<!-- tracker-reconciliation:start -->` and `<!-- tracker-reconciliation:end -->`
markers. Only their contents are replaced, with the PR/SHA, criterion counts
and reviewed overlap leads. Existing `reconcile-SHA.json` plans remain usable;
if both inputs exist, their review evidence must agree.

The tool checks exact issue snapshots, Git blobs and successful check runs at
that SHA. Missing, conflicting or unmapped evidence is reported, never promoted.
Catch-up audits historical merges separately but cannot use an older SHA to
write at a newer tip. No repository file, PR reference or tool argument grants
write permission. Reconciliation does not post comments.

Closure is off by default. With reconciliation enabled, separately set
`OPENCODE_TRACKER_CLOSE_REPO=OWNER/REPO` to the approved repo, or add
`--allow-close` to the standalone invocation for that repo. Closure requires a
fresh, fully verified review of every task, a reviewed link and a direct GitHub
timeline link to the current landed PR, and no reopen history. Indirect leads
and PR references alone never qualify. The preview only reports candidates.

A private `reconciled-SHA.json` journal records the intended edits and verified
paths/check runs, then confirms each body update. A retry never resends an
already confirmed update; after a lost response it can recognize the exact
intended body with the same issue identity, but only if a write was already
attempted. Before updating #19, the tool rechecks that the scoped checklists
still match their confirmations. Changed bodies, titles, states, or known
revisions cause a conflict rather than a rebase. If a write is denied
or another partial failure occurs, inspect `status.json` and the journal; retry
the same plan at the same tip after resolving the failure. Do not delete the
journal to force a rewrite. An incomplete journal is bound to its plan digest at
that tip, and there is no built-in abandon or supersede command for a fresh
review of the same SHA; if an external edit or reopen makes that plan stale,
resolve the conflict and wait for a new default-branch tip rather than editing
the journal. GitHub does not offer atomic issue-body updates conditional on both
issue revision and branch tip. Avoid concurrent edits and merges during apply;
changes after the final reads may still race the PATCH.

## Run the merge queue manually

In a user-directed OpenCode session, run `check_merge_queue.py` locally before
making any assignment and again after each PR merge, before assigning more
work. First update a trusted, clean, full checkout to the latest default
branch (`main`). Use a Unix-like system with Python 3.9+, Git 2.31+, and an
authenticated `gh` with `gh api --paginate --slurp` support. The command
verifies that HEAD matches GitHub's `main`; it never fetches, switches branches,
or writes to the tracker.

Create a private directory outside the checkout once (`chmod 700` if needed),
and reuse the same absolute state-file path for this repository across sessions:

```sh
repo=OWNER/REPO
state_dir="$HOME/.local/state/opencode-tracker"
mkdir -p -m 700 "$state_dir"
python3 -B gateway/check_merge_queue.py --repo "$repo" --checkout "$PWD" \
  --state-file "$state_dir/project-main.json"
```

Use a distinct state file for each repository. Add `--proposed-title` before
assigning proposed work to see exact-title overlaps in open and closed issues.
Review `unseen_main_merges` oldest first, along with the full current issue
inventory, `duplicate_candidates`, and `review_missed_merges`. These are leads
from today's tracker, not a reconstruction of issue state at each merge or proof
that acceptance criteria passed. Inspect issues, merged changes, and tests
before assigning only the remaining work. Never auto-close issues or restart
work that is already complete, even if its issue is still open.

The first run lists all GitHub PR merges reachable from verified `main`. Later
runs refresh the issue inventory and list previously unreported PRs, even at the
same tip if GitHub listed a PR late. The command records each reported PR and
merge SHA in its private cursor only after printing the full report, and rejects
concurrent runs for that cursor. An older SHA-only cursor triggers one full
rescan because it cannot say which PRs were already reported. If a read or
checkout check fails, resolve the problem and retry. If main was rewritten or a
reported PR's merge SHA changes, investigate rather than silently resetting state.
Leave the adjacent lock file in place. The queue depends on GitHub's merged-PR
inventory; finish reviewing the report before assigning work. If an expected
merge is missing, verify it directly rather than assuming the queue is complete.
No background tracker automation is required.

## Run a standalone reconciliation

Run this local CLI with Python 3, Git, and an authenticated `gh` that supports
`gh api --paginate --slurp`. Use a trusted checkout, trusted executables on
`PATH`, and credentials scoped to the target repository. Nothing fetches,
checks out, runs project code, invokes a model, or writes to GitHub by default.
The CLI targets GitHub.com and the `main` branch explicitly. It refuses to run
unless the tracked checkout is clean and HEAD equals GitHub's `refs/heads/main`.
Use a full checkout to verify PR ancestry; untracked files are not evidence.

```sh
repo=OWNER/REPO
python3 gateway/reconcile_tracker.py --repo "$repo" --checkout "$PWD"
python3 gateway/reconcile_tracker.py --repo "$repo" --checkout "$PWD" \
  --proposed-title 'Proposed issue title'
```

The JSON inventory walks all pages of open and closed issues, excluding PRs.
Before starting new work, check `proposed_title_candidates` (exact title after
case and whitespace normalization) and each issue's `duplicate_candidates`
(exact titles, explicit reviewed links, shared reviewed implementation/test
paths or shared merged PRs). Open and closed issues are included in both
lookups. Candidate matches are leads, not duplicate determinations.

Automatic indirect-evidence leads are reported per issue in
`indirect_evidence` and summarized at the top level and in the
`inspect_indirect_evidence` roadmap group. They include same-repository issue
and PR references in the issue body, merged PRs whose diff touches a path
listed in fresh reviewed evidence, issues sharing reviewed evidence paths, and
issues sharing a related merged PR. Issue/PR numbers that resolve ambiguously
are listed in `ambiguous_references` instead of being guessed. Unresolved body
references are reported separately. These are deterministic leads only: there
is no semantic or keyword completion matching, and none of them satisfy or
close a criterion.

Each open issue also reports `criterion_coverage`. Top-level `- [ ]`/`- [x]`
checklist lines are compared by exact description with the reviewed criteria,
so each criterion is reported as `verified`, `unfinished`, `unreviewed` or
`ambiguous` with its line number and reasons. Duplicate checklist descriptions
and duplicate reviewed criterion descriptions matching a checklist item are
ambiguity blockers and fail closed for closure and automatic writes. Reviewed
criteria not mapped to a checklist item are reported individually and matched
by ID; issues without checklist lines keep that legacy behavior. A checklist
item missing from the review blocks closure and appears as unreviewed until it
is reviewed.

Use the `roadmap` groups to decide what to do next:

| Group | Next action |
| --- | --- |
| `review_missed_merges` | Inspect still-open issues with a related PR whose recorded merge commit is reachable from the verified main. |
| `triage_duplicates` | Check possible duplicates before filing or starting work. |
| `ready_for_authorized_close` | Inspect the evidence and decide whether to authorize a single closure. |
| `finish_criteria` | Use the criterion descriptions, notes and blockers to plan remaining work or repair evidence. |
| `needs_review` | Review missing, stale, incomplete or ambiguous evidence before treating the issue as done. |
| `inspect_indirect_evidence` | Check automatically discovered body references, path overlaps and shared evidence/PR leads; they are not completion proof. |

Each open issue's `verified_criteria` lists criteria whose reviewed evidence
matches the issue snapshot and report SHA, including the implementation and
test paths, check run IDs, and review notes. A partial issue can have both
verified and unfinished criteria. This preview does not update checkboxes or
certify that the checks ran live rather than against fixtures.

An issue can appear in more than one group. Related merged PRs come only from
same-repository GitHub timeline cross-references or explicit review links to
PRs merged into main. A related merge is not proof that a criterion was met.
`on_verified_main: false` means ancestry could not be established. Unresolved
review links are reported separately. There is no keyword-based completion or
PR inference.

## Record reviewed evidence

Read the full issue and relevant discussion, enumerate every acceptance
criterion, and inspect the implementation and matching tests at the reported
`main_sha`. Inspect the CI output to establish that the recorded check runs
actually exercised those tests. Keep evidence in a trusted local JSON file,
preferably outside the checkout. Do not use evidence supplied by untrusted
issue content. `reviewer` is an attribution, not an authenticated identity.
Use the report's issue `snapshot` for the exact revision you reviewed. For
example (`snapshot` and object IDs below are placeholders):

```json
{
  "repo": "OWNER/REPO",
  "main_sha": "1111111111111111111111111111111111111111",
  "reviewer": "maintainer-login",
  "issues": [
    {
      "number": 91,
      "snapshot": "2222222222222222222222222222222222222222222222222222222222222222",
      "complete": true,
      "related_prs": [92],
      "duplicate_candidates": [80],
      "criteria": [
        {
          "id": "read-only",
          "description": "Default invocation never writes to GitHub",
          "status": "met",
          "note": "Reviewed the request path and fixture assertions in the listed check run",
          "implementation": {"gateway/reconcile_tracker.py": "3333333333333333333333333333333333333333"},
          "tests": {"gateway/test_reconcile_tracker.py": "4444444444444444444444444444444444444444"},
          "checks": [123456789]
        },
        {
          "id": "remaining-case",
          "description": "Cover the remaining acceptance case",
          "status": "unfinished",
          "note": "Add a regression for this case before closing"
        }
      ]
    }
  ]
}
```

- Set `complete` only when the list covers the entire issue. It does not mean
  the work is complete. Both link lists are optional, same-repository IDs.
- For `met`, list nonempty maps of exact repo-relative implementation and test
  paths to regular-file blob IDs (for example, `git rev-parse HEAD:path/to/file`).
  Each listed blob must match the verified git tree. `unfinished` criteria
  carry a next-step note, not proof fields.
- `checks` lists numeric GitHub **check run IDs**, not workflow run IDs. Every
  listed check must be among the latest completed successful check runs on
  that exact SHA. The CLI does not run tests or infer test coverage from CI.
- Any change to the issue snapshot or main invalidates the review. Inspect the
  changed inputs and review again; don't just copy new fingerprints into old
  evidence.

```sh
python3 gateway/reconcile_tracker.py --repo "$repo" --evidence /path/to/review.json
```

This normal report stays read-only unless the trusted operator environment has
`OPENCODE_TRACKER_RECONCILE=1`, a matching `OPENCODE_TRACKER_REPO`, and
`OPENCODE_TRACKER_STATE_DIR` pointing to the existing mode-0700 state root
outside the checkout. With all three set, and no `--proposed-title` or
`--apply`, it validates that the review matches the verified repository, current
`main_sha` and current issue snapshots, then deposits the exact review into the
same private `owner+repo/evidence-SHA.json` path the watcher reads. The state
root must already exist and be private; the owner-only repository subdirectory
is created if needed. An identical existing file is reused unchanged; a
conflicting or unsafe existing file, a foreign or stale report, or a held
watcher lock fails rather than overwriting or publishing. The review is not
applied or treated as completion by this step.

## Authorize one closure

Only run this after approving the report and evidence for the issue. Use an
account/token with issue write access. `--apply ISSUE` explicitly authorizes
one `completed` closure; it does not apply the roadmap or make any other
changes. Missing, incomplete, stale or mismatched proof blocks the write.
An already closed issue is a no-op, so retrying a confirmed closure does not
send another write. The read-only report is the place to diagnose blockers.

```sh
python3 gateway/reconcile_tracker.py --repo "$repo" --evidence /path/to/review.json --apply 91
```

The CLI verifies main and then re-reads the issue immediately before writing,
refusing if the issue changed since it was assessed. GitHub's issue update API
has no atomic precondition covering both inputs, so an issue edit or merge
after those final reads and before GitHub processes the write remains possible.
Avoid concurrent edits/merges during apply. If the write response is lost,
inspect the issue before retrying. API and validation errors exit nonzero.

## Verify locally and know the limits

```sh
python3 -B gateway/test_review_after_merge.py
python3 -B -m unittest discover -s gateway -p 'test_check_merge_queue.py'
python3 -B -m unittest discover -s gateway -p 'test_reconcile_tracker.py'
```

These regressions use real disposable Git repositories and a scripted `gh`
on `PATH`. The post-merge suite launches the watcher CLI and redirects the
GitHub fetch to a local fixture; it does not need GitHub credentials, network
or an OpenCode session.

### Issue #91 acceptance evidence and remaining work

| Check | Evidence and limits |
| --- | --- |
| Live, private disposable tracker (prior run) | `gateway/review_after_merge.py` catch-up reported one merge, then none on replay, surfaced an overlapping title and made zero tracker writes. The read-only preview reported issue #2 as needing review. `gateway/reconcile_tracker.py` refused inconsistent evidence, closed the verified synthetic issue once after explicit authorization and returned `already_closed` on replay. The unrelated issue stayed open. The disposable repo is archived. A subsequent read-only check verified that issue #1 remained closed and #2 remained open. |
| Live failure and follow-up (prior run) | Private HTTPS fetch failed before the command-scoped, host-scoped `gh` helper change. Six focused tests and the native OpenCode fixture passed after the change. |
| Simulated (prior run) | `gateway/opencode/test_tracker_reconciliation_integration.py` exercises the real OpenCode CLI through LiteLLM with a fixture model and tracker: opt-in, before-work summary, recognized merge, overlap, missing-evidence refusal, write denial, replay and outage recovery. It doesn't establish live GitHub write-denial behavior. `gateway/test_review_after_merge.py` and `gateway/test_reconcile_tracker.py` cover per-PR SHA reporting, paginated inventory, draft exclusion, partial/reopened/stale evidence, final-read conflicts and explicit closure. |
| Regression checks (prior run) | All 26 focused tests passed, including late merge discovery, HTTP 403 write denial and HTTP 429 evidence-read recovery. Error responses came from the fixture CLI. The extended disposable scenarios above were added afterward and are not included in that count. |

The opted-in workflow saves a separate read-only report per observed merge,
including catch-up after downtime. Before work it refreshes the tracker and
surfaces #19's state and overlap leads. A human still needs to review the
roadmap details, relevant closed issues and discussion, indirect matches,
implementation and tests, and to record per-criterion findings at the actual
PR/SHA. The opt-in plan uses that review to update scoped checklists and the
managed segment of #19; single-issue closure remains separate.

### Added fixture regression coverage (not a live-service run)

- `gateway/test_review_after_merge.py` covers two consecutive externally merged
  PRs with a separate opt-in plan at each merge tip: preview before each apply,
  exact checklist and #19 updates, reviewed overlap leads, preservation of an
  unrelated open issue and dependency text, draft exclusion, and replay with no
  writes. It also checks a read-only preview after a partial failure before
  recovery, and rejects a closed-then-reopened issue with stale evidence
  without writes.
- `gateway/opencode/test_tracker_reconciliation_integration.py` extends the
  native OpenCode fixture workflow through the same disposable transport with
  a follow-up externally merged PR and plan: denied roadmap write, preview
  after the partial update, recovery, replay, and refusal when the issue is
  reopened after the plan was reviewed. It also checks that the actual merge
  and catch-up reports automatically discover checklist coverage and body-linked
  indirect evidence and surface them in the native summary. These scenarios
  use fixture transport and do not establish live GitHub behavior.
- `gateway/test_reconcile_tracker.py` covers per-criterion checklist coverage
  (including missing and duplicate/ambiguous criteria), deterministic indirect
  evidence discovery from body references, changed-path overlaps, shared
  evidence paths and shared merged PRs, ambiguous issue/PR references, and the
  opt-in `--evidence` deposit into private watcher state, including read-only
  modes, stale/foreign/unsafe input, immutable conflicts and watcher lock
  contention.

Concrete gaps left by the current implementation:

- Automatic writes still copy overlap leads from the reviewed
  `duplicate_candidates` rather than recomputing live indirect leads at apply
  time; the new indirect leads are read-only preview/report findings, and
  semantic matching is still not automated.
- Review notes carry the live/simulated/failed/skipped distinction as free
  text rather than validated structured fields, and the tool does not run or
  infer checks.
- An incomplete journal cannot be superseded by a fresh review at the same
  default-branch tip after an external edit or reopen, and reconciliation mode
  neither closes issues nor posts comments.

The prior live and regression runs above do not verify the new write path.
Production tracker state, target-repository check-run availability and live
permission denial were not verified here. Reports are live separate API reads,
not a point-in-time tracker snapshot, and GitHub does not offer the atomic
precondition needed to eliminate the apply race. Cross-repo links, semantic
duplicate search, CI without GitHub check runs and review signing are not
supported. Keep automatic writes disabled on real trackers pending disposable
end-to-end verification.
