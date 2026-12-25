"""Fixed synthetic inputs for assignment replay, including the original 52 rows."""

from auto_holdout import Assignment, CASES


BASE = CASES + (
    Assignment("x0", "x3", "work", "SIMPLE",
               "Run the existing billing smoke test and paste the exit code."),
    Assignment("x1", "x3", "work", "MEDIUM",
               "Add a --dry-run option to the prune command using the existing preview helper. Cover both flag values."),
    Assignment("x2", "x3", "work", "COMPLEX",
               "Explain how two withdrawals commit against the same starting balance under our transaction isolation. Reconstruct the race."),
    Assignment("x3", None, "work", "REASONING",
               "Decide how to distribute the ledger across regions given conflicting write availability and audit requirements."),
    Assignment("x4", "x3", "work", "MEDIUM",
               "The migration is approved. Add nullable invoice_id to the webhook schema and regenerate the two SDKs with the existing script."),
    Assignment("x5", "x3", "work", "SIMPLE",
               "Change just the expected decimal precision in test_rounding from 3 to 4."),
    Assignment("x6", "x3", "work", "COMPLEX",
               "Review the rollback procedure for lost writes during failover. Identify any unsafe interleaving."),
    Assignment("x7", None, "work", "REASONING",
               "Choose between dual writes and change data capture for moving billing records with no downtime. Weigh recovery and ordering."),
    Assignment("x8", "x3", "work", "SIMPLE",
               "Find the file and line that define the MAX_PENDING constant."),
    Assignment("x9", "x3", "work", "MEDIUM",
               "Fix the filter so whitespace-only input shows all products. Add a regression test."),
    Assignment("x10", None, "work", "COMPLEX",
               "Why do snapshots disagree only when compaction overlaps a restore even after retrying with an empty cache? Trace the root cause."),
    Assignment("x11", None, "work", "REASONING",
               "Set the replication strategy for a mobile app handling conflicting edits from disconnected devices. Decide when convergence is acceptable."),
    Assignment("x12", None, "work", "SIMPLE",
               "Rename the heading in README from Setup to Getting Started. No other edits."),
    Assignment("x13", None, "work", "MEDIUM",
               "Use the approved Money type in the parser and serializer and update their round-trip tests."),
    Assignment("x14", None, "work", "COMPLEX",
               "Determine whether reordering the shutdown callbacks can strand a pending queue item. Prove it or find a counterexample."),
    Assignment("x15", None, "work", "REASONING",
               "Decide between embedding the query engine or running a separate service. Resolve startup, isolation and scaling tradeoffs."),
)

CHANGES = (
    Assignment("y0", "x3", "work", "SIMPLE",
               "For now just list the files containing the word ledger."),
    Assignment("y1", "x3", "work", "MEDIUM",
               "We've settled that. Wire the existing regional router into the write path and cover it with the existing mocks."),
    Assignment("y2", "x2", "work", "SIMPLE",
               "Before investigating, run the existing test that reproduces this and give the exit code."),
    Assignment("y3", "x1", "work", "COMPLEX",
               "That landed, but two jobs can still delete an object while a reader holds a lease. Find the interleaving that makes it possible."),
    Assignment("y4", "x0", "work", "REASONING",
               "Now decide whether to move billing to its own service given the latency and data isolation tradeoffs."),
    Assignment("y5", "x4", "work", "COMPLEX",
               "Review whether an older SDK can silently corrupt an invoice during a rolling deployment. Trace both directions of serialization."),
    Assignment("y6", "x5", "work", "MEDIUM",
               "Also fix the formatter so it respects the currency-specific scale and add a regression test."),
    Assignment("y7", "x6", "work", "REASONING",
               "Which migration strategy should we adopt to balance rollback safety, downtime and cost?"),
    Assignment("y8", "x7", "work", "SIMPLE",
               "Where in the codebase is the change data capture client instantiated? Just the path."),
    Assignment("y9", "x2", "work", "MEDIUM",
               "We know the cause. Add the existing lock helper around the withdrawal and cover the race with a test."),
    Assignment("y10", "x8", "work", "COMPLEX",
               "Dig into why the queue can exceed that bound when two producers signal at once despite the atomic increment."),
    Assignment("y11", "x9", "work", "REASONING",
               "Plan how to split filtering between the backend and client with offline access and privacy constraints. Choose a direction."),
)

PHRASES = (
    "yes please",
    "go ahead",
    "please proceed with that",
    "do it",
    "continue please",
    "yes, exactly that",
    "carry on from where you left off",
    "sure, do that next",
)
CONFIRMATIONS = tuple(
    Assignment(f"f{i}", task.id, "work", task.expected, "Go ahead with that task.")
    for i, task in enumerate(BASE[len(CASES):len(CASES) + len(PHRASES)])
)
VARIED = tuple(case._replace(id=f"v{i}", prompt=p) for i, (case, p) in enumerate(zip(CONFIRMATIONS, PHRASES)))
ORIGINAL = BASE + CHANGES + CONFIRMATIONS + VARIED

# Isolated matched panel under one parent: a routine correction with and without
# a long traceback, a settled multi-file fix, and a real hard case.
MATCHED = tuple({case.id: case for case in CASES}[case_id]
                for case_id in ("header", "trace", "column", "review"))

# Fixed before replay. A reference to a prior task can also introduce new work.
FRESH = (
    Assignment("document", "x7", "deliver", "SIMPLE",
               "Yes, but just change the date in the release notes to July 1."),
    Assignment("inspect", "x2", "verify", "SIMPLE",
               "Hold off on the fix. Show me the current value of PAYMENT_TIMEOUT."),
    Assignment("code", "x11", "deliver", "MEDIUM",
               "Go ahead with only the serialization part. Use the existing Delta codec and add a round-trip test."),
    Assignment("repair-name", "x8", "deliver", "MEDIUM",
               "Now handle an empty display name by falling back to the account ID. Include a test."),
    Assignment("hang", "x0", "diagnose", "COMPLEX",
               "It hangs only while the invoice writer drains. Find the wait cycle across the writer and executor."),
    Assignment("proof", "x5", "review", "COMPLEX",
               "Check whether the rounding fix survives concurrent partial refunds and retried settlements."),
    Assignment("retention", "x4", "plan", "REASONING",
               "Instead, decide how to reconcile immutable audit retention with deletion requests. Compare designs."),
    Assignment("rpc", "x12", "plan", "REASONING",
               "We need a direction on plugins. Balance process isolation against latency and choose a boundary."),
    Assignment("resume-code", "code", "deliver", "MEDIUM", "Okay, pick that back up."),
    Assignment("resume-proof", "proof", "review", "COMPLEX", "Finish what you were doing."),
    Assignment("resume-plan", "rpc", "plan", "REASONING", "Yes, let's proceed."),
    Assignment("resume-inspect", "inspect", "verify", "SIMPLE", "Please do so."),
)
