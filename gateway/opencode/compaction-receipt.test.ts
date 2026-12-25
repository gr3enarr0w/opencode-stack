import assert from "node:assert/strict"
import test from "node:test"
import { createCompactionReceipts } from "./plugins/local-routing/compaction-receipt.ts"

const endpoint = "http://127.0.0.1:4412/v1/chat/completions"
const sessionID = "ses_planted_session_value"
const secretHeader = "Bearer planted-header-secret"
const secretPrompt = "planted prompt secret /Users/private/notes.txt"
const messages = Array.from({ length: 6 }, (_, index) => ({
  role: index === 0 ? "system" : "user",
  content: `${secretPrompt} message ${index}`,
}))
const tools = [{
  type: "function",
  function: {
    name: "read",
    description: "planted secret tool body",
    parameters: { type: "object", properties: { path: { type: "string" } } },
  },
}]
const hex64 = /^[a-f0-9]{64}$/

function dispatch(n: number) {
  return n.toString(16).padStart(32, "0")
}

function request(payload: unknown, options: {
  dispatch?: string
  url?: string
  authorization?: string
} = {}) {
  const headers: Record<string, string> = {
    "content-type": "application/json",
    authorization: options.authorization ?? secretHeader,
  }
  if (options.dispatch !== undefined) headers["x-local-dispatch"] = options.dispatch
  return new Request(options.url ?? endpoint, {
    method: "POST",
    headers,
    body: JSON.stringify(payload),
  })
}

function payload(messagesValue: unknown[], toolsValue: unknown = tools) {
  return { model: "auto", messages: messagesValue, tools: toolsValue }
}

function tokenCounter() {
  let count = 0
  return () => `fixture-request-${++count}`
}

function assertRedacted(values: unknown[]) {
  const text = JSON.stringify(values)
  for (const secret of [
    sessionID, "planted_session", secretHeader, "planted-header-secret", secretPrompt,
    "/Users/private", "planted secret tool body", "message 0", "message 5", "fixture-request-",
  ]) {
    assert.equal(text.includes(secret), false, `receipt leaked ${secret}`)
  }
}

test("redacts prompts, paths, credentials and raw identifiers while recording structure and latency", async () => {
  let now = 1000
  const receipts = createCompactionReceipts({ now: () => now, token: tokenCounter() })
  const rawDispatch = dispatch(1)
  const outgoing = request(payload(messages), { dispatch: rawDispatch })
  const receipt = await receipts.request({
    sessionID,
    kind: "primary",
    model: { id: "auto" },
    request: outgoing,
  })
  assert.ok(receipt)
  assert.equal(receipt.event, "request")
  assert.equal(receipt.alias, "auto")
  assert.equal(receipt.kind, "primary")
  assert.equal(receipt.messages, 6)
  assert.equal(receipt.tools, 1)
  assert.equal(receipt.shared_messages, null)
  assert.equal(receipt.reference_messages, null)
  assert.equal(receipt.tools_match, null)
  assert.match(String(receipt.session), hex64)
  assert.match(String(receipt.id), hex64)
  assert.match(String(receipt.dispatch), hex64)
  assert.notEqual(receipt.session, sessionID)
  assert.notEqual(receipt.dispatch, rawDispatch)
  assert.equal(outgoing.bodyUsed, false)
  assert.match(await outgoing.text(), /planted prompt secret/)
  assert.equal("stage" in receipt, false)
  assert.equal("background" in receipt, false)

  now = 1250.5
  const response = await receipts.response({
    request: outgoing,
    response: new Response("ok", { status: 200 }),
  })
  assert.ok(response)
  assert.equal(response.event, "response")
  assert.equal(response.session, receipt.session)
  assert.equal(response.id, receipt.id)
  assert.equal(response.status, 200)
  assert.equal(response.latency_ms, 250.5)
  assert.equal(await receipts.response({
    request: outgoing,
    response: new Response("ok", { status: 200 }),
  }), undefined)

  assertRedacted([receipt, response])
  assert.equal(JSON.stringify([receipt, response]).includes(rawDispatch), false)
})

test("keeps two summary comparisons separate from the resumed prefix without replacing the reference", async () => {
  const receipts = createCompactionReceipts({ now: () => 10, token: tokenCounter() })
  const sent: Record<string, unknown>[] = []
  async function turn(kind: string, messagesValue: unknown[], number: number, extra: {
    stage?: string
    background?: boolean
    session?: string
    toolsValue?: unknown
  } = {}) {
    const outgoing = request(payload(messagesValue, extra.toolsValue ?? tools), { dispatch: dispatch(number) })
    const receipt = await receipts.request({
      sessionID: extra.session ?? sessionID,
      kind,
      stage: extra.stage,
      background: extra.background,
      model: { id: "auto" },
      request: outgoing,
    })
    await receipts.response({
      request: outgoing,
      response: new Response("ok", { status: 200 }),
    })
    assert.ok(receipt)
    sent.push(receipt)
    return receipt
  }

  const ordinary = await turn("primary", messages, 1)
  assert.equal(ordinary.shared_messages, null)
  assert.equal(ordinary.reference_messages, null)

  const summary1 = await turn("compaction", messages, 2)
  assert.deepEqual(
    [summary1.messages, summary1.tools, summary1.shared_messages, summary1.reference_messages, summary1.tools_match],
    [6, 1, 6, 6, true],
  )
  const summary2 = await turn("compaction", messages, 3)
  assert.deepEqual(
    [summary2.shared_messages, summary2.reference_messages, summary2.tools_match],
    [6, 6, true],
  )

  const resumedMessages = [
    messages[0],
    { role: "user", content: "planted summary replacement" },
    { role: "user", content: "resume after compaction" },
  ]
  const resumed = await turn("primary", resumedMessages, 4)
  assert.deepEqual(
    [resumed.messages, resumed.tools, resumed.shared_messages, resumed.reference_messages, resumed.tools_match],
    [3, 1, 1, 6, true],
  )

  const nextMessages = [resumedMessages[0], resumedMessages[1], { role: "user", content: "next ordinary" }]
  const next = await turn("primary", nextMessages, 5)
  assert.deepEqual(
    [next.messages, next.tools, next.shared_messages, next.reference_messages, next.tools_match],
    [3, 1, 2, 3, true],
  )

  // A summary call must not replace the ordinary reference for its sibling.
  const laterSummary = await turn("compaction", messages, 6)
  assert.deepEqual(
    [laterSummary.shared_messages, laterSummary.reference_messages],
    [1, 3],
  )
  assertRedacted(sent)
})

test("isolates structural references by session and ignores unsupported requests", async () => {
  const receipts = createCompactionReceipts({ now: () => 1, token: tokenCounter() })
  async function record(session: string, kind: string, messagesValue: unknown[], number: number) {
    return receipts.request({
      sessionID: session,
      kind,
      model: { id: "auto" },
      request: request(payload(messagesValue), { dispatch: dispatch(number) }),
    })
  }

  const firstA = await record("ses_one", "primary", messages, 1)
  const firstB = await record("ses_two", "primary", messages, 2)
  assert.equal(firstA?.shared_messages, null)
  assert.equal(firstB?.shared_messages, null)
  assert.notEqual(firstA?.session, firstB?.session)

  const summaryA = await record("ses_one", "compaction", messages, 3)
  const summaryB = await record("ses_two", "compaction", [messages[0]], 4)
  assert.deepEqual([summaryA?.shared_messages, summaryA?.reference_messages], [6, 6])
  assert.deepEqual([summaryB?.shared_messages, summaryB?.reference_messages], [1, 6])

  for (const rejected of [
    request(payload(messages), { url: "https://example.com/v1/chat/completions", dispatch: dispatch(5) }),
    request(payload(messages), { url: "http://127.0.0.1:4412/other/path", dispatch: dispatch(6) }),
  ]) {
    assert.equal(await receipts.request({
      sessionID: "ses_one",
      kind: "primary",
      model: { id: "auto" },
      request: rejected,
    }), undefined)
  }
  assert.equal(await receipts.request({
    sessionID: "ses_one",
    kind: "primary",
    model: { id: "free-repo-reader" },
    request: request(payload(messages), { dispatch: dispatch(7) }),
  }), undefined)
  assert.equal(await receipts.request({
    sessionID: "",
    kind: "primary",
    model: { id: "auto" },
    request: request(payload(messages), { dispatch: dispatch(8) }),
  }), undefined)
  assert.equal(await receipts.request({
    sessionID: "ses_one",
    kind: "primary",
    model: { id: "work" },
    request: request(payload(messages), { dispatch: dispatch(9) }),
  }) !== undefined, true)
})

test("records optional stage and background metadata only when explicitly present", async () => {
  const receipts = createCompactionReceipts({ now: () => 5, token: tokenCounter() })
  const outgoing = request(payload(messages), { dispatch: dispatch(1) })
  const receipt = await receipts.request({
    sessionID,
    kind: "primary",
    stage: "first_resumed",
    background: true,
    model: { id: "work" },
    request: outgoing,
  })
  assert.ok(receipt)
  assert.equal(receipt.stage, "first_resumed")
  assert.equal(receipt.background, true)
  assert.equal(receipt.alias, "work")

  const noResponse = await receipts.response({
    request: outgoing,
    response: { status: 99 } as Response,
  })
  assert.equal(noResponse?.status, null)

  const unknownStage = request(payload(messages), { dispatch: dispatch(2) })
  const unknown = await receipts.request({
    sessionID,
    kind: "unknown-kind",
    stage: "planted secret stage",
    model: { id: "auto" },
    request: unknownStage,
  })
  assert.ok(unknown)
  assert.equal(unknown.kind, null)
  assert.equal(unknown.stage, undefined)
  assertRedacted([receipt, unknown])
})
