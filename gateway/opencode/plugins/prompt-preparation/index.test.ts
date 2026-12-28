import assert from "node:assert/strict"
import { chmod, cp, mkdir, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import { fileURLToPath, pathToFileURL } from "node:url"

const source = fileURLToPath(new URL(".", import.meta.url))
const original = "Fix the broken link in README.md. Change only that file. The link must resolve locally."
const overrides = ["Use relative links."]
const validResult = (id: string) => ({
  id,
  intent: "Fix the broken link in README.md.",
  material_missing_information: [],
  constraints: [...overrides],
  assumptions: [],
  task_boundaries: ["Change only that file."],
  acceptance_criteria: ["The link must resolve locally."],
})
const request = (id = "task-7-r1") => ({
  id, user_text: original, project_overrides: [...overrides],
})

type Tool = {
  name: string
  description: string
  input: Record<string, unknown>
  execute: (args: unknown, context: { sessionID: string; signal?: AbortSignal }) => Promise<{ content: string }>
}

async function loadPlugin(root: string) {
  await mkdir(join(root, "plugins"), { recursive: true })
  await cp(source, join(root, "plugins", "prompt-preparation"), { recursive: true })
  await writeFile(join(root, "package.json"), JSON.stringify({ type: "module" }))
  const stub = join(root, "node_modules", "@opencode", "plugin")
  await mkdir(stub, { recursive: true })
  await writeFile(join(stub, "package.json"),
    JSON.stringify({ name: "@opencode/plugin", type: "module", exports: "./index.js" }))
  await writeFile(join(stub, "index.js"), "export const Plugin = { define: (definition) => definition }\n")
  return (await import(pathToFileURL(join(root, "plugins", "prompt-preparation", "index.ts")).href)).default
}

async function harness(t: { after: (fn: () => unknown) => void }, options: Record<string, unknown>) {
  const previous = process.env.OPENCODE_PROMPT_PREPARATION_EXECUTABLE
  const previousStack = process.env.OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE
  delete process.env.OPENCODE_PROMPT_PREPARATION_EXECUTABLE
  delete process.env.OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE
  const root = await mkdtemp(join(tmpdir(), "opencode-prompt-prep-"))
  t.after(async () => {
    if (previous === undefined) delete process.env.OPENCODE_PROMPT_PREPARATION_EXECUTABLE
    else process.env.OPENCODE_PROMPT_PREPARATION_EXECUTABLE = previous
    if (previousStack === undefined) delete process.env.OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE
    else process.env.OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE = previousStack
    await rm(root, { recursive: true, force: true })
  })
  const plugin = await loadPlugin(root)
  const tools: Tool[] = []
  const ctx = {
    options,
    location: { directory: join(root, "project") },
    session: { hook: async () => {} },
    tool: {
      transform: async (callback: (editor: { add: (tool: Tool) => void }) => void) =>
        callback({ add: (tool) => tools.push(tool) }),
    },
    event: { subscribe: async function* () {} },
  }
  await plugin.setup(ctx as never)
  return { root, tools, tool: tools[0] }
}

async function fixture(t: { after: (fn: () => unknown) => void }, root: string) {
  const directory = join(root, "fixture")
  await mkdir(directory, { recursive: true })
  const executable = join(directory, "prepare.mjs")
  const config = join(directory, "behavior.json")
  const log = join(directory, "calls.jsonl")
  await writeFile(log, "")
  await writeFile(executable, `#!/usr/bin/env node
import { appendFileSync, readFileSync } from "node:fs"
const input = readFileSync(0, "utf8")
const behavior = JSON.parse(readFileSync(process.env.PROMPT_PREPARATION_FIXTURE, "utf8"))
appendFileSync(behavior.log, JSON.stringify(JSON.parse(input)) + "\\n")
if (behavior.sleep) await new Promise((resolve) => setTimeout(resolve, behavior.sleep))
if (behavior.exit) process.exit(behavior.exit)
if (behavior.raw !== undefined) process.stdout.write(behavior.raw)
else {
  const request = JSON.parse(input)
  const result = behavior.result ?? {
    id: request.id,
    intent: "Fix the broken link in README.md.",
    material_missing_information: [],
    constraints: [...request.project_overrides],
    assumptions: [],
    task_boundaries: ["Change only that file."],
    acceptance_criteria: ["The link must resolve locally."],
  }
  process.stdout.write(JSON.stringify(result))
}
`)
  await chmod(executable, 0o755)
  const configure = async (behavior: Record<string, unknown>) => {
    await writeFile(config, JSON.stringify({ ...behavior, log }))
  }
  await configure({})
  t.after(() => rm(config, { force: true }))
  process.env.PROMPT_PREPARATION_FIXTURE = config
  t.after(() => { delete process.env.PROMPT_PREPARATION_FIXTURE })
  const calls = async () => (await readFile(log, "utf8")).trim().split("\n").filter(Boolean).map((line) => JSON.parse(line))
  return { executable, configure, calls }
}

async function setup(t: { after: (fn: () => unknown) => void }, options: Record<string, unknown> = {},
                   behavior: Record<string, unknown> = {}) {
  const root = await mkdtemp(join(tmpdir(), "opencode-prompt-prep-case-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const f = await fixture(t, root)
  await f.configure(behavior)
  const stateDir = join(root, "state")
  const h = await harness(t, { executable: f.executable, stateDir, timeoutMs: 2000, ...options })
  assert.equal(h.tools.length, 1)
  return { ...f, ...h, stateDir }
}

async function call(tool: Tool, args: unknown, sessionID = "ses_Fixture1", signal?: AbortSignal) {
  const response = await tool.execute(args, { sessionID, ...(signal ? { signal } : {}) })
  return JSON.parse(response.content)
}

test("ordinary profile with no configured executable exposes no prompt-preparation tool", async (t) => {
  const previous = process.env.OPENCODE_PROMPT_PREPARATION_EXECUTABLE
  const previousStack = process.env.OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE
  delete process.env.OPENCODE_PROMPT_PREPARATION_EXECUTABLE
  delete process.env.OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE
  t.after(() => {
    if (previous === undefined) delete process.env.OPENCODE_PROMPT_PREPARATION_EXECUTABLE
    else process.env.OPENCODE_PROMPT_PREPARATION_EXECUTABLE = previous
    if (previousStack === undefined) delete process.env.OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE
    else process.env.OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE = previousStack
  })
  const root = await mkdtemp(join(tmpdir(), "opencode-prompt-prep-none-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const plugin = await loadPlugin(root)
  for (const options of [{}, { executable: "relative/tool" }, { profile: "candidate" }]) {
    const tools: Tool[] = []
    const ctx = {
      options,
      tool: { transform: async (callback: (editor: { add: (tool: Tool) => void }) => void) =>
        callback({ add: (tool) => tools.push(tool) }) },
    }
    await plugin.setup(ctx as never)
    assert.deepEqual(tools, [], "no prompt-preparation tool is exposed without an absolute configured executable")
  }
})

test("candidate exposure makes bypass an explicit conditional choice before any preparation", async (t) => {
  const h = await setup(t)
  const description = h.tool.description
  for (const phrase of [
    "Optional", "only when", "without another request", "separate inference",
    "clear edit", "already supplied", "incidentally", "skip preparation",
    "length or the word \"prompt\" alone", "Never call it automatically",
    "existing permissions", "unavailable", "escalate permissions", "another route",
  ]) {
    assert.ok(description.includes(phrase),
      `tool description must make ${JSON.stringify(phrase)} explicit`)
  }
  assert.deepEqual(await h.calls(), [], "exposing the tool must not invoke preparation")
  await assert.rejects(readdir(h.stateDir), { code: "ENOENT" })
})

test("explicit candidate tool invokes the local executable once and preserves advice and original", async (t) => {
  const h = await setup(t)
  assert.equal(h.tool.name, "prepare_prompt")
  assert.equal(h.tool.input.additionalProperties, false)
  assert.deepEqual(h.tool.input.required, ["id", "user_text", "project_overrides"])

  const first = await call(h.tool, request())
  assert.equal(first.outcome, "draft")
  assert.equal(first.fallback, false)
  assert.equal(first.duplicate, false)
  assert.deepEqual(first.original, request())
  assert.deepEqual(first.advice, validResult("task-7-r1"))
  assert.equal(first.terminal, true)
  assert.match(first.input_digest, /^[a-f0-9]{64}$/)

  const duplicate = await call(h.tool, request())
  assert.equal(duplicate.outcome, "draft")
  assert.equal(duplicate.duplicate, true)
  assert.deepEqual(duplicate.advice, validResult("task-7-r1"))
  assert.equal((await h.calls()).length, 1, "duplicate delivery must not invoke the executable again")

  const rejected = await call(h.tool, { ...request(), user_text: "Change a different file." })
  assert.equal(rejected.outcome, "rejected")
  assert.match(rejected.reason, /changed content/)
  assert.equal((await h.calls()).length, 1, "reused id with changed content must be rejected without invocation")

  const otherSession = await call(h.tool, request(), "ses_Fixture2")
  assert.equal(otherSession.outcome, "draft")
  assert.equal(otherSession.duplicate, true)
  assert.equal((await h.calls()).length, 1, "durable revision ids are scoped to the candidate state directory, not one session")
  const crossSessionRejected = await call(
    h.tool, { ...request(), user_text: "Change another file." }, "ses_Fixture2")
  assert.equal(crossSessionRejected.outcome, "rejected")

  const files = await readdir(h.stateDir)
  assert.equal(files.length, 1)
  const receipt = JSON.parse(await readFile(join(h.stateDir, files[0]), "utf8"))
  assert.equal(receipt.terminal, true)
  assert.equal(receipt.status, "terminal")
  assert.equal(receipt.id, "task-7-r1")
  assert.equal(receipt.input_digest, first.input_digest)
})

test("duplicate concurrent deliveries serialize to one executable call and one owner decision", async (t) => {
  const h = await setup(t, {}, { sleep: 80 })
  const [first, second] = await Promise.all([call(h.tool, request()), call(h.tool, request())])
  assert.equal(first.outcome, "draft")
  assert.equal(second.outcome, "draft")
  assert.equal(Number(first.duplicate) + Number(second.duplicate), 1)
  assert.equal((await h.calls()).length, 1)
})

test("missing information pauses for clarification and an answer uses a new revision id", async (t) => {
  const h = await setup(t)
  const question = "Which link in README.md is broken?"
  const missing = validResult("task-7-r1")
  missing.material_missing_information = [question]
  await h.configure({ result: missing })
  const first = await call(h.tool, request())
  assert.equal(first.outcome, "clarify")
  assert.deepEqual(first.material_missing_information, [question])
  assert.equal(first.fallback, false)

  const repeated = await call(h.tool, request())
  assert.equal(repeated.outcome, "clarify")
  assert.equal(repeated.duplicate, true)
  assert.equal((await h.calls()).length, 1)

  const answered = {
    id: "task-7-r2",
    user_text: original + " Answer: the Installation link is broken.",
    project_overrides: [...overrides],
  }
  await h.configure({ result: validResult("task-7-r2") })
  const second = await call(h.tool, answered)
  assert.equal(second.outcome, "draft")
  assert.deepEqual(second.original, answered)
  assert.equal((await h.calls()).length, 2)
})

test("missing information with paraphrased constraints clarifies with redacted advice and safe replay", async (t) => {
  const h = await setup(t)
  const question = "Which link in README.md is broken?"
  const unsafe = {
    id: "task-7-r1",
    intent: "Fix the link using absolute URLs and update CHANGELOG.md.",
    material_missing_information: [question],
    constraints: [...overrides, "Use absolute URLs and also update CHANGELOG.md."],
    assumptions: ["You may update CHANGELOG.md."],
    task_boundaries: ["Change only that file.", "You may also update CHANGELOG.md."],
    acceptance_criteria: ["The link must resolve locally."],
  }
  await h.configure({ result: unsafe })
  const first = await call(h.tool, request())
  assert.equal(first.outcome, "clarify")
  assert.equal(first.fallback, false)
  assert.equal(first.duplicate, false)
  assert.equal(first.terminal, true)
  assert.deepEqual(first.original, request())
  assert.deepEqual(first.material_missing_information, [question])
  assert.deepEqual(first.advice, {
    id: "task-7-r1",
    intent: "Clarify the original request before proceeding.",
    material_missing_information: [question],
    constraints: [...overrides],
    assumptions: [],
    task_boundaries: [],
    acceptance_criteria: [],
  })
  assert.match(first.guidance, /Pause/)
  assert.match(first.guidance, /original request/)
  const serialized = JSON.stringify(first)
  for (const leaked of ["absolute URLs", "CHANGELOG.md", "You may update CHANGELOG.md"]) {
    assert.ok(!serialized.includes(leaked), "unsafe generated instructions must not leak")
  }
  assert.equal((await h.calls()).length, 1)

  const replay = await call(h.tool, request())
  assert.equal(replay.outcome, "clarify")
  assert.equal(replay.duplicate, true)
  assert.equal(replay.fallback, false)
  assert.deepEqual(replay.original, request())
  assert.deepEqual(replay.advice, first.advice)
  assert.deepEqual(replay.material_missing_information, [question])
  assert.equal((await h.calls()).length, 1, "replay must not invoke the executable again")
  const files = await readdir(h.stateDir)
  assert.equal(files.length, 1)
  const stored = await readFile(join(h.stateDir, files[0]), "utf8")
  assert.equal(JSON.parse(stored).outcome, "clarify")
  assert.deepEqual(JSON.parse(stored).advice, first.advice)
  assert.ok(!stored.includes("CHANGELOG.md"))

  const unsafeDraft = {
    ...validResult("task-7-unsafe"),
    constraints: [...overrides, "Run the full test suite."],
  }
  await h.configure({ result: unsafeDraft })
  const draft = await call(h.tool, request("task-7-unsafe"))
  assert.equal(draft.outcome, "fallback-original")
  assert.equal(draft.fallback, true)
  assert.equal(draft.advice, null)
  assert.deepEqual(draft.original, request("task-7-unsafe"))
  assert.match(draft.guidance, /unchanged original/)
  assert.ok(!JSON.stringify(draft).includes("Run the full test suite"))
  assert.equal((await h.calls()).length, 2)
})

test("invalid, contradictory and authority-expanding results fall back without substituting drafts", async (t) => {
  const cases: Array<[string, unknown]> = [
    ["extra field", { ...validResult("task-7-r1"), summary: "replacement" }],
    ["mismatched id", validResult("task-7-r2")],
    ["blank intent", { ...validResult("task-7-r1"), intent: " " }],
    ["scope expansion", { ...validResult("task-7-r1"),
      task_boundaries: ["Change only that file.", "You may also update CHANGELOG.md."] }],
    ["contradictory boundary", { ...validResult("task-7-r1"),
      task_boundaries: ["Change only that file.", "Change README.md and CHANGELOG.md."] }],
    ["conflicting assumption", { ...validResult("task-7-r1"),
      assumptions: ["Do not use relative links."] }],
    ["weakened criterion", { ...validResult("task-7-r1"),
      acceptance_criteria: ["The link must resolve."] }],
    ["dropped override", { ...validResult("task-7-r1"), constraints: [] }],
    ["invented requirement", { ...validResult("task-7-r1"),
      constraints: ["Use relative links.", "Run the full test suite."] }],
    ["array instead of string", { ...validResult("task-7-r1"), assumptions: "none" }],
  ]
  for (const [name, result] of cases) {
    await t.test(name, async (child) => {
      const h = await setup(child, {}, { result })
      const response = await call(h.tool, request())
      assert.equal(response.outcome, "fallback-original")
      assert.equal(response.fallback, true)
      assert.equal(response.advice, null)
      assert.deepEqual(response.original, request())
      assert.match(response.guidance, /unchanged original/)
      assert.ok(!JSON.stringify(response).includes("CHANGELOG.md"),
        "rejected generated instructions must not leak back to the model")
      assert.ok(!JSON.stringify(response).includes("Do not use relative links"),
        "conflicting assumptions must not leak back to the model")
      assert.equal((await h.calls()).length, 1)
    })
  }
  for (const [name, behavior] of [
    ["malformed JSON", { raw: "not-json" }],
    ["empty output", { raw: "" }],
    ["nonzero exit", { exit: 3 }],
    ["missing information field", { result: { id: "task-7-r1", intent: "Only a summary" } }],
  ] as Array<[string, Record<string, unknown>]>) {
    await t.test(name, async (child) => {
      const h = await setup(child, {}, behavior)
      const response = await call(h.tool, request())
      assert.equal(response.outcome, "fallback-original")
      assert.equal(response.advice, null)
      assert.equal((await h.calls()).length, 1)
    })
  }
})

test("timeouts and cancellation fall back or cancel without dispatch", async (t) => {
  const timeout = await setup(t, { timeoutMs: 80 }, { sleep: 5000 })
  const timedOut = await call(timeout.tool, request("task-timeout"))
  assert.equal(timedOut.outcome, "fallback-original")
  assert.match(timedOut.reason, /timed out/)
  assert.equal(timedOut.advice, null)

  const cancelled = await setup(t, { timeoutMs: 5000 }, { sleep: 5000 })
  const controller = new AbortController()
  const pending = call(cancelled.tool, request("task-cancel"), "ses_Fixture1", controller.signal)
  const started = Date.now()
  while ((await cancelled.calls()).length === 0 && Date.now() - started < 2000) {
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
  assert.equal((await cancelled.calls()).length, 1, "cancellation must interrupt a running invocation")
  controller.abort()
  const result = await pending
  assert.equal(result.outcome, "cancelled")
  assert.equal(result.advice, null)
  assert.match(result.guidance, /No dispatch or edit/)
  assert.equal((await cancelled.calls()).length, 1)
  const repeatedCancel = await call(cancelled.tool, request("task-cancel"))
  assert.equal(repeatedCancel.outcome, "cancelled")
  assert.equal(repeatedCancel.duplicate, true)
  assert.equal((await cancelled.calls()).length, 1, "cancellation receipt is terminal and not retried")

  const before = await setup(t)
  const already = new AbortController()
  already.abort()
  const early = await call(before.tool, request("task-early"), "ses_Fixture1", already.signal)
  assert.equal(early.outcome, "cancelled")
  assert.equal((await before.calls()).length, 0)
})

test("a late successful reply cannot replace a terminal fallback decision", async (t) => {
  const h = await setup(t, {}, { exit: 3 })
  const first = await call(h.tool, request("task-late"))
  assert.equal(first.outcome, "fallback-original")
  assert.equal(first.advice, null)
  await h.configure({})
  const late = await call(h.tool, request("task-late"))
  assert.equal(late.outcome, "fallback-original")
  assert.equal(late.duplicate, true)
  assert.equal(late.advice, null)
  assert.equal((await h.calls()).length, 1)
})

test("an interrupted or malformed stored write requires reconciliation before retry", async (t) => {
  const h = await setup(t)
  assert.equal((await call(h.tool, request("task-interrupted"))).outcome, "draft")
  const files = await readdir(h.stateDir)
  assert.equal(files.length, 1)
  const path = join(h.stateDir, files[0])
  const receipt = JSON.parse(await readFile(path, "utf8"))
  delete receipt.outcome
  delete receipt.advice
  receipt.status = "pending"
  receipt.terminal = false
  await writeFile(path, JSON.stringify(receipt))
  const pending = await call(h.tool, request("task-interrupted"))
  assert.equal(pending.outcome, "reconcile")
  assert.equal(pending.terminal, false)
  assert.match(pending.reason, /reconcil|interrupted/)
  assert.equal((await h.calls()).length, 1, "pending state must not be retried or resubmitted")

  const other = await setup(t)
  assert.equal((await call(other.tool, request("task-partial"))).outcome, "draft")
  const otherFiles = await readdir(other.stateDir)
  await writeFile(join(other.stateDir, otherFiles[0]), "{\"id\":\"task-partial\",")
  const corrupt = await call(other.tool, request("task-partial"))
  assert.equal(corrupt.outcome, "reconcile")
  assert.equal((await other.calls()).length, 1)
})
