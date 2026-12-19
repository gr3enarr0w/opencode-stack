import assert from "node:assert/strict"
import test from "node:test"
import { createTaskSignals, FREE_REPO_MODEL, TASK_FIELD } from "./plugins/local-routing/task-signals.ts"

const firstTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b40"
const secondTask = "43ccaaf6-1567-4af2-9a0e-0fc3ae887b41"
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
