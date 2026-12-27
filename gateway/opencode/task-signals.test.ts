import assert from "node:assert/strict"
import { randomUUID } from "node:crypto"
import test from "node:test"
import { createTaskSignals, createWorkerAssignments, FREE_REPO_MODEL, producerConsumerGraph, requestsTestChanges, requiresCoordination, requiresProducerConsumerDelegation, TASK_FIELD } from "./plugins/local-routing/task-signals.ts"
import "./local-routing-attribution.test.ts"
import "./orchestrator-turn.test.ts"

const parentSession = "parent-session"
const parentTaskID = "parent-task-id"

test("worker assignments bind outcomes and wait for declared prerequisites", () => {
  const a = createWorkerAssignments(() => "digest")
  a.begin("p", "t")
  a.reserve("p", "one", "calc.py", "Criterion: preserve signed addition\nCriterion: preserve public name")
  const first = a.bind("p", "one", "worker")
  const checks = a.criteriaFor("worker")
  assert.deepEqual(checks.map(c => c.text), ["preserve signed addition", "preserve public name"])
  assert.deepEqual(first.criteria, checks.map(c => c.id))
  assert.equal(JSON.stringify(first).includes("signed addition"), false)
  const reserve = () => a.reserve("p", "two", "test.py", "Depends-on: worker\nCriterion: assert sum")
  assert.throws(reserve)
  a.finish("p", "worker", "DELIVERED: changed function")
  assert.throws(reserve)
  a.review("p", "worker", "reviewer")
  assert.throws(reserve)
  a.observedRead("reviewer", "calc.py", "digest")
  assert.throws(reserve)
  a.finish("p", "reviewer", "VERIFIED: actual evidence")
  for (const brief of ["Criterion:", "Depends-on: missing", "Depends-on: worker\nDepends-on: worker"]) {
    assert.throws(() => a.reserve("p", "two", "test.py", brief))
  }
  reserve()
  assert.deepEqual(a.bind("p", "two", "tester").dependencies, [first.id])
  a.begin("other", "t")
  assert.throws(() => a.reserve("other", "two", "test.py", "Depends-on: worker"))
  a.begin("p", "new")
  assert.throws(reserve)
})

test("worker brief metadata measures UTF-8 bytes and keeps dispatch order across out-of-order binds", () => {
  const a = createWorkerAssignments()
  a.begin("p", "t")
  const firstBrief = "Criterion: preserve caf\u00e9"
  assert.throws(() => a.reserve("p", "invalid", "first.py", "Criterion:"))
  a.reserve("p", "one", "first.py", firstBrief)
  a.reserve("p", "two", "second.py", "Criterion: verify result")
  const second = a.bind("p", "two", "second-worker")
  const first = a.bind("p", "one", "first-worker")
  assert.equal(first.dispatchOrder, 1)
  assert.equal(second.dispatchOrder, 2)
  assert.equal(first.briefBytes, firstBrief.length + 1)
  assert.equal(second.briefBytes, "Criterion: verify result".length)
  assert.equal(JSON.stringify(first).includes(firstBrief), false)
  a.begin("p", "next-task")
  a.reserve("p", "one", "first.py")
  const next = a.bind("p", "one", "next-worker")
  assert.equal(next.dispatchOrder, 1)
  assert.equal(next.briefBytes, 0)
})

test("an incomplete or blocked worker cannot satisfy a prerequisite", () => {
  for (const report of ["", "DELIVERED: ", blockerA, "failed"]) {
    const a = createWorkerAssignments()
    a.begin("p", "t")
    a.reserve("p", "one", "calc.py")
    a.bind("p", "one", "worker")
    a.finish("p", "worker", report)
    assert.throws(() => a.reserve("p", "two", "test.py", "Depends-on: worker"))
  }
})

function deliveredWorker(revision = "rev-1") {
  let current = revision
  const a = createWorkerAssignments((_path: string) => current)
  a.begin("p", "task")
  a.reserve("p", "call", "calc.py")
  const original = a.bind("p", "call", "w")
  a.finish("p", "w", "DELIVERED: changed function")
  return { a, original, setRevision(next: string) { current = next } }
}

function reviewedDelivery(revision = "rev-1") {
  const delivery = deliveredWorker(revision)
  delivery.a.review("p", "w", "r")
  return delivery
}

const dependentBrief = "Depends-on: w\nCriterion: verify dependency"

test("worker assignments: verification requires a current observed read of the delivered path", () => {
  const missing = reviewedDelivery()
  assert.throws(() => missing.a.finish("p", "r", "VERIFIED: actual evidence"))
  assert.throws(() => missing.a.reserve("p", "dep", "dep.ts", dependentBrief))

  for (const failedRead of [
    (a: ReturnType<typeof createWorkerAssignments>) => a.observedRead("r", "calc.py", ""),
    (a: ReturnType<typeof createWorkerAssignments>) => a.observedRead("r", "calc.py", undefined as unknown as string),
  ]) {
    const { a } = reviewedDelivery()
    assert.throws(() => {
      failedRead(a)
      a.finish("p", "r", "VERIFIED: actual evidence")
    })
    assert.throws(() => a.reserve("p", "dep", "dep.ts", dependentBrief))
  }

  const wrongPath = reviewedDelivery()
  assert.throws(() => {
    wrongPath.a.observedRead("r", "other.py", "rev-1")
    wrongPath.a.finish("p", "r", "VERIFIED: actual evidence")
  })
  assert.throws(() => wrongPath.a.reserve("p", "dep", "dep.ts", dependentBrief))

  const changed = reviewedDelivery()
  changed.a.observedRead("r", "calc.py", "rev-1")
  changed.setRevision("rev-2")
  assert.throws(() => changed.a.finish("p", "r", "VERIFIED: actual evidence"))
  assert.throws(() => changed.a.reserve("p", "dep", "dep.ts", dependentBrief))
})

test("worker assignments: a delivered assignment accepts only one review", () => {
  const { a } = reviewedDelivery()
  assert.throws(() => a.review("p", "w", "r"))
  assert.throws(() => a.review("p", "w", "r2"))
  a.observedRead("r", "calc.py", "rev-1")
  a.finish("p", "r", "VERIFIED: actual evidence")
  a.reserve("p", "dep", "dep.ts", dependentBrief)
})

test("worker assignments: dependency fails if a verified file changes", () => {
  const { a, setRevision } = reviewedDelivery()
  a.observedRead("r", "calc.py", "rev-1")
  a.finish("p", "r", "VERIFIED: actual evidence")
  a.reserve("p", "dep", "dep.ts", dependentBrief)
  setRevision("rev-2")
  assert.throws(() => a.bind("p", "dep", "downstream"), /dependency revision changed/)
  assert.throws(() => a.reserve("p", "another", "another.ts", dependentBrief), /dependency revision changed/)
})

test("worker assignments: failed verification allows one repair with fresh verification", () => {
  const { a, original, setRevision } = reviewedDelivery()
  a.observedRead("r", "calc.py", "rev-1")
  a.finish("p", "r", "FAILED: specific gap")
  assert.throws(() => a.reserve("p", "dep", "dep.ts", dependentBrief))
  assert.throws(() => a.check("w", "calc.py"))
  const resumed = a.resume("p", "w")
  assert.notEqual(resumed.id, original.id)
  assert.equal(resumed.owner, original.owner)
  assert.equal(resumed.path, original.path)
  assert.equal(a.check("w", "calc.py").id, resumed.id)
  setRevision("rev-2")
  a.finish("p", "w", "DELIVERED: repaired gap")
  assert.throws(() => a.reserve("p", "dep", "dep.ts", dependentBrief))
  a.review("p", "w", "r2")
  assert.throws(() => a.reserve("p", "dep", "dep.ts", dependentBrief))
  a.observedRead("r2", "calc.py", "rev-2")
  a.finish("p", "r2", "VERIFIED: actual evidence")
  a.reserve("p", "dep", "dep.ts", dependentBrief)
})

test("worker assignments: a second failed verification cannot resume the worker", () => {
  const { a, setRevision } = reviewedDelivery()
  a.observedRead("r", "calc.py", "rev-1")
  a.finish("p", "r", "FAILED: specific gap")
  a.resume("p", "w")
  setRevision("rev-2")
  a.finish("p", "w", "DELIVERED: repaired gap")
  a.review("p", "w", "r2")
  a.observedRead("r2", "calc.py", "rev-2")
  assert.throws(() => a.finish("p", "r2", "FAILED: remaining gap"))
  assert.throws(() => a.resume("p", "w"))
  assert.throws(() => a.check("w", "calc.py"))
  assert.throws(() => a.reserve("p", "dep", "dep.ts", dependentBrief))
})

const blockerA = "BLOCKED: interaction conflict | evidence: failing test A"
const blockerB = "BLOCKED: guard regression | evidence: failing test B"
const decisionA = "DECISION: use guard | evidence: contract A"
const decisionB = "DECISION: narrow guard | evidence: contract B"

function bindReviewWorker() {
  const a = createWorkerAssignments()
  a.begin("p", "task")
  a.reserve("p", "call", "a.ts")
  const original = a.bind("p", "call", "w")
  return { a, original }
}

test("worker assignments: two independent reviews renew the same scope", () => {
  const { a, original } = bindReviewWorker()
  const ids = new Set([original.id])
  for (const [blocker, reviewer, decision] of [
    [blockerA, "r1", decisionA],
    [blockerB, "r2", decisionB],
  ] as const) {
    a.finish("p", "w", blocker)
    assert.throws(() => a.check("w", "a.ts"))
    assert.throws(() => a.review("foreign", "w", reviewer))
    assert.throws(() => a.review("p", "w", "w"))
    a.review("p", "w", reviewer)
    assert.throws(() => a.review("p", "w", reviewer))
    assert.throws(() => a.review("p", "w", "extra-reviewer"))
    assert.throws(() => a.check(reviewer, "a.ts"))
    assert.throws(() => a.resume("p", "w"))
    assert.throws(() => a.check("w", "a.ts"))
    a.finish("p", reviewer, decision)
    assert.throws(() => a.check("w", "a.ts"))
    const resumed = a.resume("p", "w")
    assert.ok(!ids.has(resumed.id))
    ids.add(resumed.id)
    const { owner, parent, parentSession, path, scopeRevision, criteria, dependencies } = resumed
    assert.deepEqual({ owner, parent, parentSession, path, scopeRevision, criteria, dependencies }, {
      owner: original.owner, parent: original.parent, parentSession: original.parentSession,
      path: original.path, scopeRevision: original.scopeRevision,
      criteria: original.criteria, dependencies: original.dependencies,
    })
    assert.throws(() => a.resume("p", "w"))
    assert.equal(a.check("w", "a.ts").id, resumed.id)
  }
})

test("worker assignments: invalid blocker reports cannot open review", () => {
  for (const report of ["BLOCKED: interaction conflict", "BLOCKED: interaction conflict | evidence:   "]) {
    const { a } = bindReviewWorker()
    assert.throws(() => a.finish("p", "w", report))
    assert.throws(() => a.review("p", "w", "r1"))
    assert.throws(() => a.resume("p", "w"))
    assert.throws(() => a.check("w", "a.ts"))
  }
})

test("worker assignments: repeated blocker or decision cannot renew edits", () => {
  for (const repeat of ["blocker", "decision"]) {
    const { a } = bindReviewWorker()
    a.finish("p", "w", blockerA)
    a.review("p", "w", "r1")
    a.finish("p", "r1", decisionA)
    a.resume("p", "w")
    if (repeat === "blocker") {
      assert.throws(() => a.finish("p", "w", blockerA))
      assert.throws(() => a.review("p", "w", "r2"))
    } else {
      a.finish("p", "w", blockerB)
      a.review("p", "w", "r2")
      assert.throws(() => a.finish("p", "r2", decisionA))
    }
    assert.throws(() => a.resume("p", "w"))
    assert.throws(() => a.check("w", "a.ts"))
  }
})

test("worker assignments: invalid decision reports cannot renew edits", () => {
  for (const report of [
    "DECISION: use guard",
    "DECISION: use guard | evidence:   ",
    "DECISION: answer | evidence: contract",
    "DECISION: use guard | evidence: proof",
  ]) {
    const { a } = bindReviewWorker()
    a.finish("p", "w", blockerA)
    a.review("p", "w", "r1")
    assert.throws(() => a.finish("p", "r1", report))
    assert.throws(() => a.resume("p", "w"))
    assert.throws(() => a.check("w", "a.ts"))
  }
})

test("worker assignments: missing, failed, canceled, or stale reviews cannot renew edits", () => {
  for (const outcome of ["missing", "failed", "canceled", "stale"]) {
    const { a } = bindReviewWorker()
    a.finish("p", "w", blockerA)
    a.review("p", "w", "r1")
    if (outcome === "missing") assert.throws(() => a.finish("p", "r1"), /invalid DECISION/)
    if (outcome === "failed") assert.throws(() => a.finish("p", "r1", "FAILED: could not verify contract A"), /invalid DECISION/)
    if (outcome === "canceled") a.cancel("p", "r1")
    if (outcome === "stale") {
      a.finish("p", "r1", decisionA)
      a.begin("p", "new-task")
    }
    assert.throws(() => a.resume("p", "w"), outcome)
    assert.throws(() => a.check("w", "a.ts"), outcome)
    assert.throws(() => a.check("r1", "a.ts"), outcome)
  }
})

test("worker assignments: routine finish closes edits without opening review", () => {
  const { a } = bindReviewWorker()
  a.finish("p", "w")
  assert.throws(() => a.review("p", "w", "r1"))
  assert.throws(() => a.resume("p", "w"))
  assert.throws(() => a.check("w", "a.ts"))
})

test("worker assignments: overlapping children keep distinct grants", () => {
  const a = createWorkerAssignments()
  a.begin(parentSession, parentTaskID)
  a.reserve(parentSession, "call-1", "src/a.ts")
  a.reserve(parentSession, "call-2", "src/b.ts")
  const r1 = a.bind(parentSession, "call-1", "child-1")
  const r2 = a.bind(parentSession, "call-2", "child-2")
  assert.notEqual(r1.id, r2.id)
  assert.equal(r1.parent, parentTaskID)
  assert.equal(r1.owner, "child-1")
  assert.equal(r1.parentSession, parentSession)
  assert.equal(r1.scopeRevision, r2.scopeRevision)
  assert.notDeepEqual(r1.criteria, r2.criteria)
  assert.deepEqual(r1.dependencies, [])
  assert.deepEqual([r1.path, r2.path], ["src/a.ts", "src/b.ts"])
  assert.throws(() => a.check("child-1", "src/b.ts"))
  assert.equal(a.check("child-1", "src/a.ts").id, r1.id)
  assert.equal(a.check("child-2", "src/b.ts").id, r2.id)
})

test("worker assignments: reservation and lifecycle guards", () => {
  const a = createWorkerAssignments()
  a.begin(parentSession, parentTaskID)
  a.reserve(parentSession, "call-1", "src/A.ts")
  assert.throws(() => a.reserve(parentSession, "call-2", "src/a.ts"), /reserv/i)
  assert.throws(() => a.finish(parentSession, "child-1"))
  const r = a.bind(parentSession, "call-1", "child-1")
  assert.throws(() => a.check("child-1", "src/a.ts"))
  assert.throws(() => a.finish("other", "child-1"))
  assert.equal(a.check("child-1", "src/A.ts").id, r.id)
  assert.equal(a.finish(parentSession, "child-1").id, r.id)
  assert.throws(() => a.finish(parentSession, "child-1"))
  assert.throws(() => a.check("child-1", "src/a.ts"))
})

test("worker assignments: stale results and writes after new begin", () => {
  const a = createWorkerAssignments()
  a.begin(parentSession, parentTaskID)
  a.reserve(parentSession, "call-1", "src/a.ts")
  const r = a.bind(parentSession, "call-1", "child-1")
  a.begin(parentSession, "other-parent-task")
  assert.throws(() => a.check("child-1", "src/a.ts"))
  assert.throws(() => a.finish(parentSession, "child-1"))
  assert.throws(() => a.bind(parentSession, "call-1", "child-2"))
  assert.equal(r.path, "src/a.ts")
})

test("worker assignments: traversal rejected and missing child has no grant", () => {
  const a = createWorkerAssignments()
  a.begin(parentSession, parentTaskID)
  assert.throws(() => a.reserve(parentSession, "call-1", "../secret.ts"))
  assert.throws(() => a.reserve(parentSession, "call-1", "/etc/passwd"))
  assert.throws(() => a.check("missing-child", "src/a.ts"))
  assert.throws(() => a.check("missing-child", "../secret.ts"))
})

test("worker assignments: consumer graph enforces fresh verified producers before reservation", () => {
  const revisions = new Map([
    ["src/east.json", "east-1"], ["src/west.json", "west-1"],
    ["src/total.json", "total-1"], ["src/notes.txt", "notes-1"],
  ])
  const a = createWorkerAssignments((path) => revisions.get(path) ?? "rev")
  const graph = { consumer: "src/total.json", producers: ["src/east.json", "src/west.json"] }
  a.begin("p", "task", graph)
  a.begin("p", "task")
  assert.throws(() => a.reserve("p", "consumer", "src/total.json", "Criterion: sum"),
    /producer session missing/)
  assert.throws(() => a.reserve("p", "notes", "src/notes.txt", "Criterion: keep note"),
    /outside coordinated assignment/)
  a.reserve("p", "east-call", "src/east.json", "Criterion: east")
  a.reserve("p", "west-call", "src/west.json", "Criterion: west")
  const east = a.bind("p", "east-call", "east-worker")
  const west = a.bind("p", "west-call", "west-worker")
  assert.throws(() => a.reserve("p", "consumer", "src/total.json", "Criterion: sum"),
    /dependency not verified/)
  a.finish("p", "east-worker", "DELIVERED: east")
  a.review("p", "east-worker", "east-review")
  a.observedRead("east-review", "src/east.json", "east-1")
  a.finish("p", "east-review", "VERIFIED: east")
  assert.throws(() => a.reserve("p", "consumer", "src/total.json", "Criterion: sum"),
    /dependency not verified/)
  assert.throws(() => a.reserve("p", "consumer", "src/total.json",
    "Depends-on: east-worker\nCriterion: sum"), /exactly/)
  a.finish("p", "west-worker", "DELIVERED: west")
  a.review("p", "west-worker", "west-review")
  a.observedRead("west-review", "src/west.json", "west-1")
  a.finish("p", "west-review", "VERIFIED: west")
  for (const brief of [
    "Depends-on: east-worker\nCriterion: sum",
    "Depends-on: east-worker\nDepends-on: west-worker\nDepends-on: notes-worker\nCriterion: sum",
    "Depends-on: east-worker\nDepends-on: missing-worker\nCriterion: sum",
  ]) {
    assert.throws(() => a.reserve("p", "consumer", "src/total.json", brief), /exactly/, brief)
  }
  revisions.set("src/west.json", "west-2")
  assert.throws(() => a.reserve("p", "consumer", "src/total.json", "Criterion: sum"),
    /dependency revision changed/)
  revisions.set("src/west.json", "west-1")
  a.reserve("p", "consumer", "src/total.json",
    "Depends-on: east-worker\nDepends-on: west-worker\nCriterion: sum")
  assert.deepEqual(a.bind("p", "consumer", "consumer-worker").dependencies, [east.id, west.id])
})

test("worker assignments: retained consumer graph infers omitted dependencies on the same task", () => {
  const a = createWorkerAssignments(() => "rev")
  const graph = { consumer: "total.txt", producers: ["left.txt", "right.txt"] }
  a.begin("p", "task", graph)
  a.begin("p", "task")
  assert.throws(() => a.reserve("p", "consumer", "total.txt", "Criterion: total"),
    /producer session missing/)
  const produce = (call: string, path: string, worker: string) => {
    a.reserve("p", call, path)
    const record = a.bind("p", call, worker)
    a.finish("p", worker, "DELIVERED: done")
    a.review("p", worker, `${worker}-review`)
    a.observedRead(`${worker}-review`, path, "rev")
    a.finish("p", `${worker}-review`, "VERIFIED: evidence")
    return record
  }
  const left = produce("left-call", "left.txt", "left-worker")
  const right = produce("right-call", "right.txt", "right-worker")
  a.reserve("p", "consumer", "total.txt", "Criterion: total")
  assert.deepEqual(a.bind("p", "consumer", "consumer-worker").dependencies, [left.id, right.id])
  a.begin("p", "next-task")
  a.reserve("p", "consumer", "total.txt", "Criterion: ordinary")
  assert.deepEqual(a.bind("p", "consumer", "next-worker").dependencies, [])
})

const firstTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b40"
const secondTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b41"
const parentTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b42"
const childTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b43"
const otherTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b44"
const missingTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b45"
const ambigOwnerTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b46"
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

test("untrusted missing-task primary and compaction requests receive fresh telemetry-only correlation", () => {
  const signals = createTaskSignals()
  signals.activate(session, [])
  const primary = signals.telemetryRequest(turn)
  assert.ok(primary)
  assert.deepEqual(Object.keys(primary).sort(), ["kind", "session", "task"])
  assert.equal(primary.session, session)
  assert.equal(primary.kind, "primary")
  assert.match(primary.task, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
  assert.notEqual(primary.task, firstTask)
  assert.equal(signals.request(turn), undefined)
  const compaction = signals.telemetryRequest({ ...turn, kind: "compaction", model: "auto" })
  assert.ok(compaction)
  assert.deepEqual(Object.keys(compaction).sort(), ["kind", "session", "task"])
  assert.equal(compaction.session, session)
  assert.equal(compaction.kind, "compaction")
  assert.notEqual(compaction.task, primary.task)
  const repeated = signals.telemetryRequest({ ...turn, model: "work" })
  assert.notEqual(repeated?.task, primary.task)
  assert.equal(signals.request(turn), undefined)
})

test("telemetry fallback is restricted to untrusted local work/auto primary and compaction requests", () => {
  const untrusted = createTaskSignals()
  const disabled = createTaskSignals({ trustedAssignments: false })
  for (const model of ["work", "auto"]) {
    for (const kind of ["primary", "compaction"]) {
      for (const signals of [untrusted, disabled]) {
        const metadata = signals.telemetryRequest({ ...turn, model, kind })
        assert.ok(metadata)
        assert.equal(metadata.session, session)
        assert.equal(metadata.kind, kind)
      }
    }
  }
  for (const input of [
    { ...turn, url: "http://127.0.0.1:4411/v1/chat/completions" },
    { ...turn, url: "https://example.org/v1/chat/completions" },
    { ...turn, url: "http://127.0.0.1:4412/chat/completions" },
    { ...turn, url: "http://127.0.0.1:4412/v1" },
    { ...turn, url: "not a url" },
    { ...turn, sessionID: "bad" },
    { ...turn, sessionID: "ses_" },
    { ...turn, model: FREE_REPO_MODEL },
    { ...turn, model: "secondary" },
    { ...turn, kind: "secondary" },
    { ...turn, kind: "helper" },
    { ...turn, kind: "resume" },
  ]) {
    assert.equal(untrusted.telemetryRequest(input), undefined, JSON.stringify(input))
  }
  const trusted = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } })
  const trustedTrue = createTaskSignals({ trustedAssignments: true })
  assert.equal(trusted.telemetryRequest(turn), undefined)
  assert.equal(trusted.telemetryRequest({ ...turn, kind: "compaction", model: "auto" }), undefined)
  assert.equal(trustedTrue.telemetryRequest(turn), undefined)
  assert.equal(untrusted.request(turn), undefined)
})

test("routing metadata is emitted only for the exact trusted local LiteLLM origin", () => {
  const signals = createTaskSignals()
  signals.activate(session, prompt())
  assert.deepEqual(signals.request(turn), { session, task: firstTask, kind: "primary" })
  const ephemeral = "http://127.0.0.1:45678/v1/chat/completions"
  assert.equal(signals.request({ ...turn, url: ephemeral }), undefined)
  assert.equal(signals.telemetryRequest({ ...turn, url: ephemeral }), undefined)
  assert.equal(signals.request({ ...turn, url: "http://localhost:4412/v1/chat/completions" }), undefined)

  const telemetry = createTaskSignals()
  telemetry.activate(session, [])
  const correlated = telemetry.telemetryRequest(turn)
  assert.ok(correlated)
  assert.deepEqual(Object.keys(correlated).sort(), ["kind", "session", "task"])
  assert.equal(telemetry.telemetryRequest({ ...turn, url: ephemeral }), undefined)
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

test("trusted early child prompt binds at session.created and parent completes only after child return", () => {
  const signals = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } })
  assert.equal(signals.dispatchAssignment({
    ownerSession: ownerA, messageID: "native-parent-prompt", taskID: parentTask,
  }).taskID, parentTask)
  const prompted = signals.dispatchAssignment({
    ownerSession: ownerB, messageID: "native-child-prompt", taskID: childTask,
    parentAssignment: signals.parentAssignmentFor(ownerB),
  })
  assert.equal(prompted.taskID, childTask)
  assert.equal(prompted.assignment?.parentAssignment, null)
  assert.equal(prompted.assignment?.state, "active")
  signals.attachHelper(ownerB, ownerA, envelope("native-child-created", 90))
  assert.equal(signals.parentAssignmentFor(ownerB), parentTask)
  assert.equal(signals.parentAssignmentFor(ownerA), null)
  assert.deepEqual(signals.assignmentFor(ownerB), {
    taskID: childTask, ownerSession: ownerB, parentAssignment: parentTask, scopeRevision: scope,
    dependencies: [], criteria: ["tests"], state: "active",
  })
  assert.equal(signals.assignmentFor(ownerA)?.taskID, parentTask)
  assert.deepEqual(signals.startExecution(ownerA, envelope("native-parent-start-1", 100)), {
    sessionID: ownerA, taskID: parentTask, startedAt: 100,
  })
  const interim = signals.finished(ownerA, "succeeded", envelope("native-parent-result-1", 110))
  assert.equal(interim, undefined)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  assert.equal(signals.assignmentFor(ownerA)?.taskID, parentTask)
  assert.deepEqual(signals.startExecution(ownerB, envelope("native-child-start", 120)), {
    sessionID: ownerB, taskID: childTask, startedAt: 120,
  })
  const childDone = signals.finished(ownerB, "succeeded", envelope("native-child-result", 130))
  assert.equal(childDone?.task, childTask)
  assert.equal(childDone?.execution, "succeeded")
  assert.equal(childDone?.rejected, undefined)
  assert.equal(signals.assignmentFor(ownerB), undefined)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  assert.deepEqual(signals.startExecution(ownerA, envelope("native-parent-start-2", 140)), {
    sessionID: ownerA, taskID: parentTask, startedAt: 140,
  })
  assert.equal(signals.executionContext(ownerA)?.taskID, parentTask)
  const final = signals.finished(ownerA, "succeeded", envelope("native-parent-result-2", 150))
  assert.equal(final?.task, parentTask)
  assert.equal(final?.execution, "succeeded")
  assert.equal(final?.rejected, undefined)
  assert.equal(signals.assignmentFor(ownerA), undefined)
})

test("trusted parallel child returns and replayed lifecycle events settle the parent once", () => {
  const signals = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } })
  assert.equal(signals.dispatchAssignment({
    ownerSession: ownerA, messageID: "parallel-parent", taskID: parentTask,
  }).taskID, parentTask)
  assert.equal(signals.dispatchAssignment({
    ownerSession: ownerB, messageID: "parallel-b-prompt", taskID: childTask,
    parentAssignment: signals.parentAssignmentFor(ownerB),
  }).taskID, childTask)
  assert.equal(signals.dispatchAssignment({
    ownerSession: ownerC, messageID: "parallel-c-prompt", taskID: otherTask,
    parentAssignment: signals.parentAssignmentFor(ownerC),
  }).taskID, otherTask)
  signals.attachHelper(ownerB, ownerA, envelope("parallel-b-created", 90))
  signals.attachHelper(ownerC, ownerA, envelope("parallel-c-created", 95))
  assert.equal(signals.parentAssignmentFor(ownerB), parentTask)
  assert.equal(signals.parentAssignmentFor(ownerC), parentTask)
  assert.equal(signals.assignmentFor(ownerB)?.parentAssignment, parentTask)
  assert.equal(signals.assignmentFor(ownerC)?.parentAssignment, parentTask)
  signals.attachHelper(ownerB, ownerA, envelope("parallel-b-created", 90))
  assert.equal(signals.parentAssignmentFor(ownerB), parentTask)
  assert.equal(signals.assignmentFor(ownerB)?.taskID, childTask)
  assert.equal(signals.assignmentFor(ownerB)?.parentAssignment, parentTask)
  const replayedDispatch = signals.dispatchAssignment({
    ownerSession: ownerB, messageID: "parallel-b-prompt", parentAssignment: signals.parentAssignmentFor(ownerB),
  })
  assert.equal(replayedDispatch.taskID, childTask)
  assert.equal(replayedDispatch.duplicate, true)
  assert.equal(replayedDispatch.assignment?.state, "active")
  assert.equal(replayedDispatch.assignment?.parentAssignment, parentTask)
  assert.deepEqual(signals.startExecution(ownerA, envelope("parallel-parent-start-1", 100)), {
    sessionID: ownerA, taskID: parentTask, startedAt: 100,
  })
  const interim = signals.finished(ownerA, "succeeded", envelope("parallel-parent-result-1", 110))
  assert.equal(interim, undefined)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  assert.deepEqual(signals.startExecution(ownerB, envelope("parallel-b-start", 120)), {
    sessionID: ownerB, taskID: childTask, startedAt: 120,
  })
  assert.deepEqual(signals.startExecution(ownerB, envelope("parallel-b-start", 120)), {
    taskID: childTask, rejected: "duplicate_event",
  })
  const bDone = signals.finished(ownerB, "succeeded", envelope("parallel-b-result", 130))
  assert.equal(bDone?.task, childTask)
  assert.equal(bDone?.rejected, undefined)
  assert.equal(signals.assignmentFor(ownerB), undefined)
  assert.equal(signals.finished(ownerB, "succeeded", envelope("parallel-b-result", 130)), undefined)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  assert.deepEqual(signals.startExecution(ownerC, envelope("parallel-c-start", 140)), {
    sessionID: ownerC, taskID: otherTask, startedAt: 140,
  })
  const cDone = signals.finished(ownerC, "succeeded", envelope("parallel-c-result", 150))
  assert.equal(cDone?.task, otherTask)
  assert.equal(cDone?.rejected, undefined)
  assert.equal(signals.assignmentFor(ownerC), undefined)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  assert.deepEqual(signals.startExecution(ownerA, envelope("parallel-parent-start-2", 200)), {
    sessionID: ownerA, taskID: parentTask, startedAt: 200,
  })
  assert.deepEqual(signals.finished(ownerA, "succeeded", envelope("parallel-parent-result-1", 110)), {
    task: parentTask, execution: "succeeded", rejected: "duplicate_event",
  })
  assert.deepEqual(signals.executionContext(ownerA), {
    sessionID: ownerA, taskID: parentTask, startedAt: 200,
  })
  const final = signals.finished(ownerA, "succeeded", envelope("parallel-parent-result-2", 210))
  assert.equal(final?.task, parentTask)
  assert.equal(final?.rejected, undefined)
  assert.equal(signals.assignmentFor(ownerA), undefined)
  assert.equal(signals.finished(ownerA, "succeeded", envelope("parallel-parent-result-2", 210)), undefined)
  assert.equal(signals.assignmentFor(ownerA), undefined)
  assert.equal(signals.finished(ownerB, "succeeded", envelope("parallel-b-result", 130)), undefined)
})

test("trusted same-execution child settlement is acknowledged by the post-return primary request", () => {
  const signals = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } })
  assert.equal(signals.dispatchAssignment({
    ownerSession: ownerA, messageID: "same-exec-parent", taskID: parentTask,
  }).taskID, parentTask)
  assert.equal(signals.dispatchAssignment({
    ownerSession: ownerB, messageID: "same-exec-child", taskID: childTask,
    parentAssignment: signals.parentAssignmentFor(ownerB),
  }).taskID, childTask)
  signals.attachHelper(ownerB, ownerA, envelope("same-exec-child-created", 90))
  assert.equal(signals.parentAssignmentFor(ownerB), parentTask)
  assert.deepEqual(signals.startExecution(ownerA, envelope("same-exec-parent-start", 100)), {
    sessionID: ownerA, taskID: parentTask, startedAt: 100,
  })
  // A parent primary request while the child is pending must not release it.
  assert.deepEqual(signals.request({ ...turn, sessionID: ownerA }), {
    session: ownerA, task: parentTask, kind: "primary",
  })
  assert.equal(signals.completeAssignment({
    taskID: parentTask, ownerSession: ownerA, scopeRevision: scope, criteria: ["tests"],
  }), undefined)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  assert.deepEqual(signals.startExecution(ownerB, envelope("same-exec-child-start", 110)), {
    sessionID: ownerB, taskID: childTask, startedAt: 110,
  })
  const childDone = signals.finished(ownerB, "succeeded", envelope("same-exec-child-result", 120))
  assert.equal(childDone?.task, childTask)
  assert.equal(childDone?.rejected, undefined)
  assert.equal(signals.assignmentFor(ownerB), undefined)
  // The child settles within the parent execution without emitting a parent success.
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  assert.deepEqual(signals.executionContext(ownerA), {
    sessionID: ownerA, taskID: parentTask, startedAt: 100,
  })
  // The post-return parent primary request acknowledges settled children in the same execution.
  assert.deepEqual(signals.request({ ...turn, sessionID: ownerA, model: "auto" }), {
    session: ownerA, task: parentTask, kind: "primary",
  })
  const final = signals.finished(ownerA, "succeeded", envelope("same-exec-parent-result", 130))
  assert.equal(final?.task, parentTask)
  assert.equal(final?.execution, "succeeded")
  assert.equal(final?.observed_check, "not_observed")
  assert.equal(final?.rejected, undefined)
  assert.equal(signals.assignmentFor(ownerA), undefined)
  // Final completion is emitted exactly once and terminal replays stay ignored.
  assert.equal(signals.finished(ownerA, "succeeded", envelope("same-exec-parent-result", 130)), undefined)
  assert.equal(signals.finished(ownerA, "succeeded", envelope("same-exec-parent-result-replay", 140)), undefined)
})

test("trusted remembered and active dispatch reuse reject revoked scope, stale parents, and foreign owners", () => {
  const signals = createTaskSignals({
    trustedAssignments: { approvedScopeRevisions: [scope], scopeRevision: scope, criteria: ["tests"] },
  })
  assert.equal(signals.dispatchAssignment({
    ownerSession: ownerA, messageID: "reuse-parent", taskID: parentTask,
  }).taskID, parentTask)
  const dispatched = signals.dispatchAssignment({
    ownerSession: ownerB, messageID: "reuse-child", taskID: childTask, parentAssignment: parentTask,
  })
  assert.equal(dispatched.taskID, childTask)
  const baseline = signals.assignmentFor(ownerB)
  assert.deepEqual(baseline, {
    taskID: childTask, ownerSession: ownerB, parentAssignment: parentTask, scopeRevision: scope,
    dependencies: [], criteria: ["tests"], state: "active",
  })
  assert.deepEqual(signals.dispatchAssignment({
    ownerSession: ownerC, messageID: "reuse-child", parentAssignment: parentTask,
  }), { rejected: "owner_changed" })
  assert.equal(signals.assignmentFor(ownerC), undefined)
  assert.equal(signals.revokeScopeRevision(scope), true)
  assert.deepEqual(signals.dispatchAssignment({
    ownerSession: ownerB, messageID: "reuse-child", parentAssignment: parentTask,
  }), { rejected: "scope_changed" })
  assert.deepEqual(signals.dispatchAssignment({
    ownerSession: ownerB, messageID: "active-reuse", parentAssignment: parentTask,
  }), { rejected: "scope_changed" })
  assert.deepEqual(signals.assignmentFor(ownerB), baseline)
  assert.equal(signals.assignmentFor(ownerA)?.state, "active")
  assert.equal(signals.approveScopeRevision(scope), true)
  signals.remove(ownerA)
  assert.equal(signals.assignmentFor(ownerA), undefined)
  assert.deepEqual(signals.dispatchAssignment({
    ownerSession: ownerB, messageID: "reuse-child", parentAssignment: parentTask,
  }), { rejected: "parent_unavailable" })
  assert.deepEqual(signals.dispatchAssignment({
    ownerSession: ownerB, messageID: "active-reuse", parentAssignment: parentTask,
  }), { rejected: "parent_unavailable" })
  assert.deepEqual(signals.assignmentFor(ownerB), baseline)
  assert.equal(signals.assignmentFor(ownerC), undefined)
})

test("trusted prompt metadata never infers parents and legacy activation is retained", () => {
  const trusted = createTaskSignals({ trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } })
  assert.equal(trusted.dispatchAssignment({
    ownerSession: ownerA, messageID: "metadata-parent", taskID: parentTask,
  }).taskID, parentTask)
  const metadataPrompt = [{
    role: "user",
    metadata: {
      [TASK_FIELD]: childTask, parent: parentTask, parentAssignment: parentTask, parentID: parentTask,
      parentSession: ownerA, parentTaskID: parentTask, sessionID: ownerA,
    },
  }]
  trusted.activate(ownerB, metadataPrompt)
  assert.equal(trusted.assignmentFor(ownerB), undefined)
  assert.ok(trusted.bindAssignment({
    taskID: childTask, ownerSession: ownerB, scopeRevision: scope, criteria: ["tests"],
  }))
  trusted.activate(ownerB, metadataPrompt)
  assert.deepEqual(trusted.assignmentFor(ownerB), {
    taskID: childTask, ownerSession: ownerB, parentAssignment: null, scopeRevision: scope,
    dependencies: [], criteria: ["tests"], state: "active",
  })
  assert.deepEqual(trusted.startExecution(ownerA, envelope("metadata-parent-start", 100)), {
    sessionID: ownerA, taskID: parentTask, startedAt: 100,
  })
  const completed = trusted.finished(ownerA, "succeeded", envelope("metadata-parent-result", 110))
  assert.equal(completed?.task, parentTask)
  assert.equal(completed?.rejected, undefined)
  assert.equal(trusted.assignmentFor(ownerA), undefined)

  const legacy = createTaskSignals()
  const legacyPrompt = [{
    role: "user",
    metadata: {
      [TASK_FIELD]: firstTask, parent: parentTask, parentAssignment: parentTask, parentSession: ownerA,
    },
  }]
  legacy.activate(session, legacyPrompt)
  legacy.attachHelper(helper, session)
  assert.equal(legacy.request(turn)?.task, firstTask)
  assert.deepEqual(legacy.request({ ...turn, sessionID: helper, model: FREE_REPO_MODEL }),
    { session: helper, task: firstTask, kind: "helper" })
  readFailure(legacy, "metadata-tool-1")
  readFailure(legacy, "metadata-tool-2")
  assert.equal(legacy.request(turn)?.outcome, "repeated_tool_failure")
  assert.equal(legacy.finished(session, "succeeded")?.task, firstTask)
})

const waitOptions = { trustedAssignments: { scopeRevision: scope, criteria: ["tests"] } }
const primaryRequest = (sessionID = ownerA, model = "work", kind = "primary") => ({
  sessionID, kind, model, url: "http://127.0.0.1:4412/v1/chat/completions",
})

test("trusted primary work and auto wait for same-task execution before returning metadata", async () => {
  const legacy = createTaskSignals()
  legacy.activate(session, prompt())
  assert.equal(legacy.waitForExecution({ sessionID: session, kind: "primary", model: "work" }), undefined)

  const signals = createTaskSignals(waitOptions)
  assert.equal(signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "work" }), undefined)
  signals.dispatchAssignment({ ownerSession: ownerA, messageID: "wait-a", taskID: firstTask })
  assert.equal(signals.waitForExecution({ sessionID: ownerA, kind: "secondary", model: "work" }), undefined)
  assert.equal(signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: FREE_REPO_MODEL }), undefined)
  assert.equal(signals.waitForExecution({ sessionID: "bad", kind: "primary", model: "work" }), undefined)

  const waiting = signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "work" })
  assert.ok(waiting)
  assert.equal(signals.request(primaryRequest(ownerA)), undefined)
  assert.equal(signals.startExecution(ownerA, envelope("wait-a-start", 100))?.taskID, firstTask)
  assert.equal(await waiting, true)
  assert.equal(signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "work" }), undefined)
  assert.deepEqual(signals.request(primaryRequest(ownerA)), {
    session: ownerA, task: firstTask, kind: "primary",
  })
  assert.equal(signals.finished(ownerA, "succeeded", envelope("wait-a-success", 110))?.task, firstTask)

  signals.dispatchAssignment({ ownerSession: ownerA, messageID: "wait-b", taskID: secondTask })
  const autoWaiting = signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "auto" })
  assert.ok(autoWaiting)
  assert.equal(signals.startExecution(ownerA, envelope("wait-b-start", 200))?.taskID, secondTask)
  assert.equal(await autoWaiting, true)
  assert.deepEqual(signals.request(primaryRequest(ownerA, "auto")), {
    session: ownerA, task: secondTask, kind: "primary",
  })
})

test("trusted execution readiness times out false and the request fails closed", async () => {
  const signals = createTaskSignals(waitOptions)
  signals.dispatchAssignment({ ownerSession: ownerA, messageID: "timeout-a", taskID: firstTask })
  const waiting = signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "work" })
  assert.ok(waiting)
  assert.equal(await waiting, false)
  assert.equal(signals.request(primaryRequest(ownerA)), undefined)
})

test("trusted readiness fails closed on revocation while foreign starts never wake it", async () => {
  const signals = createTaskSignals({
    trustedAssignments: { approvedScopeRevisions: [scope], scopeRevision: scope, criteria: ["tests"] },
  })
  signals.dispatchAssignment({ ownerSession: ownerA, messageID: "revoke-a", taskID: firstTask })
  signals.dispatchAssignment({ ownerSession: ownerB, messageID: "foreign-b", taskID: secondTask })
  const waiting = signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "work" })
  assert.ok(waiting)
  let settled: boolean | undefined
  void waiting.then((value) => { settled = value })
  assert.equal(signals.startExecution(ownerB, envelope("foreign-b-start", 100))?.taskID, secondTask)
  await Promise.resolve()
  assert.equal(settled, undefined)
  assert.equal(signals.revokeScopeRevision(scope), true)
  assert.equal(await waiting, false)
  assert.equal(signals.request(primaryRequest(ownerA)), undefined)
  assert.equal(signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "work" }), undefined)
})

test("trusted readiness fails closed on removal, replacement, and rejected or ambiguous starts", async () => {
  const signals = createTaskSignals(waitOptions)
  signals.dispatchAssignment({ ownerSession: ownerA, messageID: "remove-a", taskID: firstTask })
  const removed = signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "work" })
  assert.ok(removed)
  signals.remove(ownerA)
  assert.equal(await removed, false)
  assert.equal(signals.request(primaryRequest(ownerA)), undefined)

  signals.bindAssignment({ taskID: firstTask, ownerSession: ownerA, scopeRevision: scope, criteria: ["tests"] })
  const replaced = signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "work" })
  assert.ok(replaced)
  signals.completeAssignment({ taskID: firstTask, ownerSession: ownerA, scopeRevision: scope, criteria: ["tests"] })
  signals.bindAssignment({ taskID: secondTask, ownerSession: ownerA, scopeRevision: scope, criteria: ["tests"] })
  assert.equal(await replaced, false)
  assert.equal(signals.request(primaryRequest(ownerA)), undefined)
  assert.equal(signals.startExecution(ownerA, envelope("replace-start", 100))?.taskID, secondTask)

  signals.bindAssignment({ taskID: otherTask, ownerSession: ownerC, scopeRevision: scope, criteria: ["tests"] })
  const invalid = signals.waitForExecution({ sessionID: ownerC, kind: "primary", model: "auto" })
  assert.ok(invalid)
  assert.deepEqual(signals.startExecution(ownerC, { id: "", created: 200 }), {
    taskID: otherTask, rejected: "invalid_envelope",
  })
  assert.equal(await invalid, false)
  assert.equal(signals.request(primaryRequest(ownerC)), undefined)

  assert.ok(signals.bindAssignment({ taskID: ambigOwnerTask, ownerSession: ownerB, scopeRevision: scope, criteria: ["tests"] }))
  assert.ok(signals.startExecution(ownerB, envelope("ambig-first", 300)))
  assert.equal(signals.finished(ownerB, "succeeded", envelope("ambig-finish", 400))?.task, ambigOwnerTask)
  signals.bindAssignment({ taskID: childTask, ownerSession: ownerB, scopeRevision: scope, criteria: ["tests"] })
  const ambiguous = signals.waitForExecution({ sessionID: ownerB, kind: "primary", model: "work" })
  assert.ok(ambiguous)
  assert.deepEqual(signals.startExecution(ownerB, envelope("ambig-tied", 400)), {
    taskID: childTask, rejected: "ambiguous_execution",
  })
  assert.equal(await ambiguous, false)
  assert.equal(signals.request(primaryRequest(ownerB)), undefined)
})

test("trusted execution waiters are globally bounded and settle together on start", async () => {
  const signals = createTaskSignals(waitOptions)
  signals.dispatchAssignment({ ownerSession: ownerA, messageID: "capacity-a", taskID: firstTask })
  const pending: Promise<boolean>[] = []
  for (let index = 0; index < 256; index += 1) {
    const waiting = signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "work" })
    assert.ok(waiting)
    pending.push(waiting)
  }
  const overflow = signals.waitForExecution({ sessionID: ownerA, kind: "primary", model: "work" })
  assert.ok(overflow)
  assert.equal(await overflow, false)
  signals.startExecution(ownerA, envelope("capacity-start", 100))
  assert.deepEqual(await Promise.all(pending), Array(256).fill(true))
})

test("explicit developer and test file pairs require coordination", () => {
  assert.equal(requiresCoordination("Fix add so it returns the sum.", ["existing.txt"], ["tests/check.py"]), false)
  assert.equal(requiresCoordination("Fix existing.txt and tests/check.py", ["existing.txt"], ["tests/check.py"]), true)
  assert.equal(requiresCoordination("Fix add so it returns the sum. Add a regression asserting add(2, 3) equals 5.", ["existing.txt"], ["tests/check.py"]), true)
})

test("partial named developer files require coordination only with an explicit test request", () => {
  assert.equal(requiresCoordination("Fix the calculator and add regression coverage", ["src/calc.ts"], ["tests/calc.test.ts"]), true)
  assert.equal(requiresCoordination("Update the tests for add", ["src/calc.ts"], ["tests/calc.test.ts"]), true)
  assert.equal(requiresCoordination("Fix the calculator\nadd regression coverage", ["src/calc.ts"], ["tests/calc.test.ts"]), true)
})

test("ordinary fixes, run-existing-test requests, and scope-only requests do not require coordination", () => {
  assert.equal(requiresCoordination("Fix the calculator", ["src/calc.ts"], ["tests/calc.test.ts"]), false)
  assert.equal(requiresCoordination("Fix negatives", ["src/calc.ts"], ["tests/calc.test.ts"]), false)
  assert.equal(requiresCoordination("run existing tests", ["src/calc.ts"], ["tests/calc.test.ts"]), false)
  assert.equal(requiresCoordination("Do not add tests", ["src/calc.ts"], ["tests/calc.test.ts"]), false)
  assert.equal(requiresCoordination("Fix the calculator and add regression coverage", ["src/calc.ts"], []), false)
  assert.equal(requiresCoordination("Fix the calculator and add regression coverage", [], ["tests/calc.test.ts"]), false)
})

test("incidental test mentions do not require coordination for a partial developer request", () => {
  for (const text of [
    "Fix the calculator; regression tests are currently green",
    "Fix the calculator and note the test output in a comment",
    "Fix the calculator; add regression coverage later",
    "Fix the calculator without adding regression coverage",
  ]) {
    assert.equal(requiresCoordination(text, ["src/calc.ts"], ["tests/calc.test.ts"]), false, text)
  }
})

test("similar partial filenames are not developer scope for coordination", () => {
  for (const developerFiles of [["calc.ts"], ["src/calculator.ts"], ["src/calc.ts.bak"], ["src/calc"]]) {
    for (const text of [
      "Fix src/calc.ts and tests/calc.test.ts",
    ]) {
      assert.equal(requiresCoordination(text, developerFiles, ["tests/calc.test.ts"]), false, `${developerFiles}: ${text}`)
    }
  }
})

test("requestsTestChanges identifies explicit test-change requests in plain strings", () => {
  assert.equal(requestsTestChanges("Fix add and add a regression"), true)
  assert.equal(requestsTestChanges("Update the tests for add"), true)
  assert.equal(requestsTestChanges("Fix add"), false)
  assert.equal(requestsTestChanges("Run existing tests"), false)
  assert.equal(requestsTestChanges("Do not add tests"), false)
})

test("producer/consumer delegation requires explicit files and a result dependency", () => {
  const target = "Set the count in east.json to 7 and in west.json to 8. "
    + "Update total.json to reflect the sum of the resulting counts. "
    + "Keep the existing JSON schema. Change nothing else."
  assert.equal(requiresProducerConsumerDelegation(target), true)
  assert.equal(requiresProducerConsumerDelegation(
    "Set alpha.txt to 11 and beta.txt to 12. Update combined.txt with the sum of the resulting values."
  ), true)
  assert.equal(requiresProducerConsumerDelegation(
    "Set alpha.txt to 11 and beta.txt to 12, then update combined.txt with the sum of the resulting values."
  ), true)
  assert.equal(requiresProducerConsumerDelegation(
    "Set alpha.txt to 11. Set beta.txt to 12. Update combined.txt to equal the sum of the updated values."
  ), true)
})

test("producer/consumer detection captures exact normalized paths safely", () => {
  assert.deepEqual(producerConsumerGraph(
    "Set  the count\tin `src/east.json` to 7 and (src/west.json) to 8, then update "
    + "./src/total.json to reflect the sum of the resulting counts.",
  ), { consumer: "src/total.json", producers: ["src/east.json", "src/west.json"] })
  assert.equal(producerConsumerGraph(
    "Set ../east.json to 7 and ../west.json to 8. "
    + "Update ../total.json to reflect the sum of the resulting counts.",
  ), undefined)
})

test("producer/consumer delegation does not trigger from file count or unrelated changes", () => {
  for (const text of [
    "Update east.json, west.json, and total.json to 0.",
    "Set east.json to 7 and west.json to 8.",
    "Set east.json to 7 and west.json to 8. Update total.json to 15.",
    "Set east.json to 7. Update total.json to reflect the resulting count.",
    "Set east.json to 7 and west.json to 8. Update total.json without changing the schema.",
    "Set east.json to 7 and west.json to 8. Add regression coverage for total.json.",
    "Set east.json to 7 based on west.json. Update total.json to reflect the sum of the resulting counts.",
    "Set east.json to 7 and west.json to 8. Do not update total.json to reflect the sum of the resulting counts.",
  ]) {
    assert.equal(requiresProducerConsumerDelegation(text), false, text)
  }
})
