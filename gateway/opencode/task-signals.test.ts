import assert from "node:assert/strict"
import { randomUUID } from "node:crypto"
import test from "node:test"
import { createTaskSignals, FREE_REPO_MODEL, TASK_FIELD } from "./plugins/local-routing/task-signals.ts"

const firstTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b40"
const secondTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b41"
const parentTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b42"
const childTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b43"
const otherTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b44"
const missingTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b45"
const scope = "scope-v1"
const ownerA = "ses_ownerA"
const ownerB = "ses_ownerB"
const ownerC = "ses_ownerC"
const ownerD = "ses_ownerD"
const envelope = (id: string, created: number) => ({ id, created })
const session = "ses_fixture"
const helper = "ses_helper"
const prompt = (id = firstTask) => [{ role: "user", metadata: { [TASK_FIELD]: id } }]
const turn = { sessionID: session, kind: "primary", model: "work", url: "http://127.0.0.1:4412/v1/chat/completions" }
type Signals = ReturnType<typeof createTaskSignals>
const outcome = (signals: Signals) => signals.request(turn)?.outcome

function check(signals: Signals, id: string, exitCode = 1, output = "2 failed", command = "npm test") {
  signals.observe({
    sessionID: session, id, status: "completed", tool: "shell", input: { command, workdir: "/fixture" },
    result: { output: { exitCode, output } },
  })
}

const edit = (signals: Signals) => signals.observe({
  sessionID: session, id: "edit", status: "completed", tool: "edit", input: { filePath: "test.ts" },
})

function readFailure(signals: Signals, id: string, message = "Unexpected tool response", filePath = "fixture.ts") {
  signals.observe({ sessionID: session, id, status: "error", tool: "read", input: { filePath }, error: { message } })
}

test("a repeated failing check needs an observed repair, and qualifies just once per task", () => {
  const signals = createTaskSignals()
  signals.activate(session, prompt())
  check(signals, "check-1")
  check(signals, "check-2")
  assert.equal(outcome(signals), undefined)
  edit(signals)
  check(signals, "check-3", 1, "not ok 1 - assertion\n# fail 1\n# cancelled 0", "npm test")
  const pending = signals.request(turn)
  assert.equal(pending?.outcome, "check_failed_after_repair")
  assert.ok(pending?.outcomeID)
  assert.deepEqual(signals.request(turn), pending)
  const request = new Request(turn.url, { headers: {
    "x-local-session": session, "x-local-task": firstTask, "x-local-kind": "primary",
    "x-local-outcome-id": pending.outcomeID,
  } })
  signals.acknowledge(request, new Response())
  assert.deepEqual(signals.request(turn), pending)
  signals.acknowledge(request, new Response(null, { headers: { "x-local-outcome-ack": secondTask } }))
  assert.deepEqual(signals.request(turn), pending)
  signals.acknowledge(request, new Response(null, { headers: { "x-local-outcome-ack": pending.outcomeID } }))
  assert.equal(outcome(signals), undefined)
  assert.equal(signals.finished(session, "succeeded")?.observed_check, "failed")
})

test("a recovered or unrecognized check gives no signal", () => {
  const signals = createTaskSignals()
  signals.activate(session, prompt())
  check(signals, "pre")
  edit(signals)
  check(signals, "post", 1, "Tests: 2 failed, 8 passed")
  check(signals, "recover", 0, "10 passed")
  check(signals, "infra", 1, "npm command not found")
  check(signals, "unknown", 1, "2 failed", "grep foo bar")
  check(signals, "compound", 1, "2 failed", "npm test && echo done")
  assert.equal(outcome(signals), undefined)
  assert.equal(signals.finished(session, "succeeded")?.observed_check, "passed")
})

test("only distinct failures of the same read operation qualify", () => {
  const signals = createTaskSignals()
  signals.activate(session, prompt())
  readFailure(signals, "tool-1", "403 Forbidden")
  readFailure(signals, "tool-2", "403 Forbidden")
  assert.equal(outcome(signals), undefined)
  readFailure(signals, "tool-3")
  readFailure(signals, "tool-3")
  readFailure(signals, "tool-4", "Unexpected tool failure", "other.ts")
  assert.equal(outcome(signals), undefined)
  readFailure(signals, "tool-5", "Unexpected tool failure", "other.ts")
  assert.equal(outcome(signals), "repeated_tool_failure")
})

test("a successful repeat cancels an unconsumed read signal", () => {
  const signals = createTaskSignals()
  signals.activate(session, prompt())
  readFailure(signals, "tool-1")
  readFailure(signals, "tool-2")
  signals.observe({ sessionID: session, id: "tool-3", status: "completed", tool: "read", input: { filePath: "fixture.ts" } })
  assert.equal(outcome(signals), undefined)
})

test("auxiliary, helper, retired, and nonlocal requests never consume a quality signal", () => {
  const signals = createTaskSignals()
  signals.activate(session, prompt())
  signals.attachHelper(helper, session)
  readFailure(signals, "tool-1")
  readFailure(signals, "tool-2")
  assert.deepEqual(signals.request({ ...turn, kind: "compaction" }), { session, task: firstTask, kind: "compaction" })
  assert.equal(signals.request({ ...turn, url: "http://127.0.0.1:4411/v1/chat/completions" }), undefined)
  assert.equal(signals.request({ ...turn, url: "https://example.org/v1/chat/completions" }), undefined)
  assert.deepEqual(signals.request({ ...turn, sessionID: helper, model: FREE_REPO_MODEL }),
    { session: helper, task: firstTask, kind: "helper" })
  assert.equal(outcome(signals), "repeated_tool_failure")
})

test("task IDs follow the active prompt and only bounded metadata is retained", () => {
  const signals = createTaskSignals()
  signals.activate(session, prompt())
  check(signals, "check-1")
  signals.activate(session, [...prompt(), ...prompt(secondTask)])
  assert.equal(signals.request(turn)?.task, secondTask)
  assert.equal(outcome(signals), undefined)
  const item = signals.finished(session, "succeeded")
  assert.deepEqual(Object.keys(item ?? {}).sort(), ["elapsed_ms", "execution", "observed_check", "task"])
  assert.equal(item?.observed_check, "not_observed")
})

test("auto receives the same primary task signal as work", () => {
  const signals = createTaskSignals()
  signals.activate(session, prompt())
  readFailure(signals, "auto-1")
  readFailure(signals, "auto-2")
  assert.equal(signals.request({ ...turn, model: "auto" })?.outcome, "repeated_tool_failure")
})

test("trusted stale execution rejects a revoked scope without completing the assignment", () => {
  const signals = createTaskSignals({
    trustedAssignments: { approvedScopeRevisions: [scope], scopeRevision: scope, criteria: ["tests"] },
  })
  const dispatched = signals.dispatchAssignment({ ownerSession: ownerA, messageID: "stale-message", taskID: firstTask })
  assert.equal(dispatched.taskID, firstTask)
  assert.equal(dispatched.assignment?.state, "active")
  const started = signals.startExecution(ownerA, envelope("stale-start", 100))
  assert.equal(started?.taskID, firstTask)
  assert.equal(signals.revokeScopeRevision(scope), true)
  assert.deepEqual(signals.finished(ownerA, "succeeded", envelope("stale-result", 110)), {
    task: firstTask, execution: "succeeded", rejected: "scope_changed",
  })
  const remaining = signals.assignmentFor(ownerA)
  assert.equal(remaining?.taskID, firstTask)
  assert.equal(remaining?.state, "active")
  assert.equal(signals.finished(ownerA, "succeeded", envelope("stale-result", 110)), undefined)
  assert.equal(signals.approveScopeRevision(scope), true)
  assert.ok(signals.startExecution(ownerA, envelope("stale-restart", 200)))
  const completed = signals.finished(ownerA, "succeeded", envelope("stale-success", 210))
  assert.equal(completed?.task, firstTask)
  assert.equal(completed?.observed_check, "not_observed")
  assert.equal(completed?.rejected, undefined)
  assert.equal(signals.assignmentFor(ownerA), undefined)
})

test("trusted duplicate dispatch and lifecycle calls are idempotent", async () => {
  const signals = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } })
  const first = signals.dispatchAssignment({ ownerSession: ownerA, messageID: "duplicate-message", taskID: firstTask })
  assert.equal(first.taskID, firstTask)
  assert.equal(first.duplicate, undefined)
  assert.equal(first.assignment?.taskID, firstTask)
  const repeated = signals.dispatchAssignment({ ownerSession: ownerA, messageID: "duplicate-message" })
  assert.equal(repeated.taskID, firstTask)
  assert.equal(repeated.duplicate, true)
  assert.deepEqual(repeated.assignment, first.assignment)
  const newMessage = signals.dispatchAssignment({ ownerSession: ownerA, messageID: "another-message" })
  assert.equal(newMessage.taskID, firstTask)
  assert.equal(newMessage.duplicate, true)
  assert.equal(signals.dispatchAssignment({ ownerSession: ownerB, messageID: "duplicate-message" }).rejected, "owner_changed")
  assert.equal(signals.bindAssignment({
    taskID: firstTask, ownerSession: ownerC, scopeRevision: scope, criteria: ["tests"],
  }), undefined)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  const started = signals.startExecution(ownerA, envelope("duplicate-start", 1000))
  assert.deepEqual(started, { sessionID: ownerA, taskID: firstTask, startedAt: 1000 })
  await new Promise(resolve => setTimeout(resolve, 5))
  assert.deepEqual(signals.startExecution(ownerA, envelope("duplicate-start", 1000)), {
    taskID: firstTask, rejected: "duplicate_event",
  })
  assert.deepEqual(signals.executionContext(ownerA), started)
  const completed = signals.completeAssignment({
    taskID: firstTask, ownerSession: ownerA, scopeRevision: scope, criteria: ["tests"],
  })
  assert.equal(completed?.state, "completed")
  assert.equal(signals.completeAssignment({
    taskID: firstTask, ownerSession: ownerA, scopeRevision: scope, criteria: ["tests"],
  }), undefined)
  assert.ok(signals.bindAssignment({
    taskID: secondTask, ownerSession: ownerC, scopeRevision: scope, criteria: ["tests"],
  }))
  assert.deepEqual(signals.startExecution(ownerC, envelope("duplicate-c-start", 2000)), {
    sessionID: ownerC, taskID: secondTask, startedAt: 2000,
  })
  assert.equal(signals.finished(ownerC, "succeeded", envelope("duplicate-c-success", 2010))?.task, secondTask)
  assert.equal(signals.finished(ownerC, "succeeded", envelope("duplicate-c-retry", 2020)), undefined)
  assert.equal(signals.completeAssignment({
    taskID: secondTask, ownerSession: ownerC, scopeRevision: scope, criteria: ["tests"],
  }), undefined)
})

test("trusted foreign owners cannot mutate an active assignment", () => {
  const signals = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } })
  const dispatched = signals.dispatchAssignment({ ownerSession: ownerA, messageID: "owned-message", taskID: firstTask })
  assert.equal(dispatched.taskID, firstTask)
  assert.equal(signals.startExecution(ownerB), undefined)
  assert.equal(signals.finished(ownerB, "succeeded"), undefined)
  assert.equal(signals.completeAssignment({
    taskID: firstTask, ownerSession: ownerB, scopeRevision: scope, criteria: ["tests"],
  }), undefined)
  assert.equal(signals.continueAssignment({
    taskID: firstTask, ownerSession: ownerB, scopeRevision: scope, criteria: ["tests"],
  }), undefined)
  assert.equal(signals.dispatchAssignment({ ownerSession: ownerB, messageID: "owned-message" }).rejected, "owner_changed")
  assert.equal(signals.dispatchAssignment({ ownerSession: ownerB, taskID: firstTask }).rejected, "duplicate_task")
  assert.equal(signals.completeAssignment({
    taskID: firstTask, ownerSession: ownerA, scopeRevision: scope, criteria: ["unrelated"],
  }), undefined)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  const started = signals.startExecution(ownerA, envelope("foreign-a-start", 100))
  assert.ok(started && "startedAt" in started)
  assert.equal(signals.finished(ownerB, "succeeded", envelope("foreign-b-finish", 110)), undefined)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  assert.equal(signals.finished(ownerA, "succeeded", envelope("foreign-a-success", 120))?.task, firstTask)
  assert.equal(signals.assignmentFor(ownerA), undefined)
})

test("trusted dependencies and parents are enforced at bind and completion", () => {
  const signals = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests", "lint"] } })
  assert.ok(signals.bindAssignment({ taskID: firstTask, ownerSession: ownerA, scopeRevision: scope, criteria: ["tests"] }))
  assert.equal(signals.bindAssignment({
    taskID: secondTask, ownerSession: ownerB, scopeRevision: scope, criteria: ["tests"], dependencies: [firstTask],
  }), undefined)
  assert.equal(signals.completeAssignment({
    taskID: firstTask, ownerSession: ownerA, scopeRevision: scope, criteria: ["tests"],
  })?.state, "completed")
  assert.ok(signals.bindAssignment({
    taskID: secondTask, ownerSession: ownerB, scopeRevision: scope, criteria: ["tests"], dependencies: [firstTask],
  }))
  assert.equal(signals.completeAssignment({
    taskID: secondTask, ownerSession: ownerB, scopeRevision: scope, criteria: ["tests"],
  })?.state, "completed")
  assert.ok(signals.bindAssignment({ taskID: parentTask, ownerSession: ownerC, scopeRevision: scope, criteria: ["tests"] }))
  assert.equal(signals.bindAssignment({
    taskID: otherTask, ownerSession: ownerC, scopeRevision: scope, criteria: ["tests"], parentAssignment: parentTask,
  }), undefined)
  assert.equal(signals.bindAssignment({
    taskID: otherTask, ownerSession: ownerD, scopeRevision: scope, criteria: ["tests"], parentAssignment: missingTask,
  }), undefined)
  assert.ok(signals.bindAssignment({
    taskID: childTask, ownerSession: ownerD, scopeRevision: scope, criteria: ["tests", "lint"], parentAssignment: parentTask,
  }))
  assert.equal(signals.completeAssignment({
    taskID: childTask, ownerSession: ownerD, scopeRevision: scope, criteria: ["unrelated"],
  }), undefined)
  assert.equal(signals.assignmentFor(ownerD)?.state, "active")
  assert.deepEqual(signals.startExecution(ownerD, envelope("dependent-child-start", 300)), {
    sessionID: ownerD, taskID: childTask, startedAt: 300,
  })
  signals.remove(ownerC)
  assert.deepEqual(signals.finished(ownerD, "succeeded", envelope("dependent-child-result", 310)), {
    task: childTask, execution: "succeeded", rejected: "dependency_changed",
  })
  assert.equal(signals.completeAssignment({
    taskID: childTask, ownerSession: ownerD, scopeRevision: scope, criteria: ["tests", "lint"],
  }), undefined)
  assert.equal(signals.assignmentFor(ownerD)?.state, "active")
})

test("trusted replay rejects older and tied terminals without closing the new execution", () => {
  const signals = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } })
  assert.equal(signals.dispatchAssignment({
    ownerSession: ownerA, messageID: "replay-a", taskID: firstTask,
  }).taskID, firstTask)
  assert.deepEqual(signals.startExecution(ownerA, envelope("replay-a-start", 100)), {
    sessionID: ownerA, taskID: firstTask, startedAt: 100,
  })
  assert.equal(signals.finished(ownerA, "succeeded", envelope("replay-a-success", 110))?.task, firstTask)
  const second = signals.dispatchAssignment({ ownerSession: ownerA, messageID: "replay-b" })
  assert.ok(second.taskID && second.taskID !== firstTask)
  const currentTask = second.taskID
  assert.deepEqual(signals.startExecution(ownerA, envelope("replay-b-start", 200)), {
    sessionID: ownerA, taskID: currentTask, startedAt: 200,
  })
  assert.deepEqual(signals.finished(ownerA, "succeeded", envelope("replay-a-success", 110)), {
    task: currentTask, execution: "succeeded", rejected: "duplicate_event",
  })
  assert.deepEqual(signals.finished(ownerA, "succeeded", envelope("replay-a-delayed", 150)), {
    task: currentTask, execution: "succeeded", rejected: "stale_execution",
  })
  assert.deepEqual(signals.finished(ownerA, "succeeded", envelope("replay-tied", 200)), {
    task: currentTask, execution: "succeeded", rejected: "ambiguous_execution",
  })
  assert.deepEqual(signals.finished(ownerA, "succeeded", { id: "", created: 205 }), {
    task: currentTask, execution: "succeeded", rejected: "invalid_envelope",
  })
  assert.equal(signals.assignmentFor(ownerA)?.taskID, currentTask)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  const finished = signals.finished(ownerA, "succeeded", envelope("replay-b-success", 210))
  assert.equal(finished?.task, currentTask)
  assert.equal(finished?.execution, "succeeded")
  assert.equal(finished?.rejected, undefined)
  assert.equal(signals.assignmentFor(ownerA), undefined)
})

test("trusted overlapping starts fail closed without consuming another result", () => {
  const signals = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } })
  assert.ok(signals.bindAssignment({
    taskID: firstTask, ownerSession: ownerA, scopeRevision: scope, criteria: ["tests"],
  }))
  assert.deepEqual(signals.startExecution(ownerA, envelope("overlap-start-1", 100)), {
    sessionID: ownerA, taskID: firstTask, startedAt: 100,
  })
  assert.deepEqual(signals.startExecution(ownerA, envelope("overlap-start-2", 200)), {
    taskID: firstTask, rejected: "ambiguous_execution",
  })
  assert.deepEqual(signals.finished(ownerA, "succeeded", envelope("overlap-success", 300)), {
    task: firstTask, execution: "succeeded", rejected: "ambiguous_execution",
  })
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
})

test("trusted assignment registry remains bounded and evicts old completed work", () => {
  const signals = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } })
  const taskIDs: string[] = []
  for (let index = 0; index < 256; index += 1) {
    const taskID = randomUUID()
    const owner = `ses_owner${index}`
    taskIDs.push(taskID)
    assert.ok(signals.bindAssignment({ taskID, ownerSession: owner, scopeRevision: scope, criteria: ["tests"] }))
    assert.equal(signals.completeAssignment({
      taskID, ownerSession: owner, scopeRevision: scope, criteria: ["tests"],
    })?.state, "completed")
  }
  assert.ok(signals.bindAssignment({
    taskID: randomUUID(), ownerSession: "ses_nextowner", scopeRevision: scope, criteria: ["tests"],
  }))
  assert.equal(signals.bindAssignment({
    taskID: randomUUID(), ownerSession: "ses_dependentowner", scopeRevision: scope, criteria: ["tests"],
    dependencies: [taskIDs[0]],
  }), undefined)
})
