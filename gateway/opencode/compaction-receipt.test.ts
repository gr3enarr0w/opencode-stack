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
    sessionID, "planted_session", "ses_failed_summary", "ses_no_step",
    "ses_other_compaction", "ses_idle_boundary", "ses_event_target",
    "ses_background_wake", "ses_ambiguous_first", "ses_interleaved_second",
    secretHeader, "planted-header-secret", secretPrompt, "planted stage secret",
    "secret-shell", "/Users/private", "planted secret tool body", "message 0",
    "message 5", "fixture-request-",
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

test("preserves an explicitly unused summary without guessing when metadata is absent", async () => {
  const receipts = createCompactionReceipts({ now: () => 5, token: tokenCounter() })
  const summary = (number: number, metadata: { unused?: unknown }) => receipts.request({
    sessionID,
    kind: "compaction",
    model: { id: "auto" },
    request: request(payload(messages), { dispatch: dispatch(number) }),
    ...metadata,
  })
  const unused = await summary(1, { unused: true })
  const used = await summary(2, { unused: false })
  const unknown = await summary(3, {})
  const untrusted = await summary(4, { unused: secretPrompt })
  assert.equal(unused?.unused, true)
  assert.equal(used?.unused, false)
  assert.equal(unknown?.unused, undefined)
  assert.equal(untrusted?.unused, undefined)
  assertRedacted([unused, used, unknown, untrusted])
})

async function lifecycleRequest(
  receipts: ReturnType<typeof createCompactionReceipts>,
  session: string,
  kind: string,
  messagesValue: unknown[],
  number: number,
  extra: Record<string, unknown> = {},
  status = 200,
) {
  const outgoing = request(payload(messagesValue), { dispatch: dispatch(number) })
  const receipt = await receipts.request({
    sessionID: session,
    kind,
    model: { id: "auto" },
    request: outgoing,
    ...extra,
  })
  await receipts.response({
    request: outgoing,
    response: new Response("ok", { status }),
  })
  assert.ok(receipt)
  return receipt
}

test("captures conservative lifecycle stages for a successful compaction and next turn", async () => {
  const receipts = createCompactionReceipts({ now: () => 20, token: tokenCounter() })
  const sent: Record<string, unknown>[] = []
  receipts.prompt({ sessionID, delivery: "immediate" })
  receipts.step({ sessionID, first: true })
  const ordinary = await lifecycleRequest(receipts, sessionID, "primary", messages, 1)
  sent.push(ordinary)
  assert.equal("stage" in ordinary, false)

  const summary = await lifecycleRequest(receipts, sessionID, "compaction", messages, 2)
  sent.push(summary)
  assert.equal("stage" in summary, false)
  receipts.compaction({ sessionID })
  receipts.step({ sessionID, first: false })
  const resumedMessages = [
    messages[0],
    { role: "user", content: "planted summary replacement" },
  ]
  const resumed = await lifecycleRequest(receipts, sessionID, "primary", resumedMessages, 3)
  sent.push(resumed)
  assert.equal(resumed.stage, "first_resumed")

  receipts.idle({ sessionID, background: [] })
  receipts.prompt({ sessionID, delivery: { mode: "immediate" } })
  receipts.step({ sessionID, first: true })
  const next = await lifecycleRequest(
    receipts, sessionID, "primary",
    [resumedMessages[0], resumedMessages[1], { role: "user", content: "next" }], 4,
  )
  sent.push(next)
  assert.equal(next.stage, "next_ordinary")
  assert.equal(next.background, false)
  assertRedacted(sent)
})

test("failed or missing compaction evidence leaves the next turn unknown", async () => {
  const receipts = createCompactionReceipts({ now: () => 30, token: tokenCounter() })
  const sessions = ["ses_failed_summary", "ses_no_step", "ses_other_compaction",
    "ses_idle_boundary", "ses_event_target"]
  const sent: Record<string, unknown>[] = []

  // A failed summary response does not establish successful same-session compaction.
  sent.push(await lifecycleRequest(receipts, sessions[0], "primary", messages, 1))
  sent.push(await lifecycleRequest(receipts, sessions[0], "compaction", messages, 2, {}, 500))
  receipts.step({ sessionID: sessions[0], first: false })
  const failed = await lifecycleRequest(receipts, sessions[0], "primary", messages, 3)
  sent.push(failed)
  assert.equal("stage" in failed, false)

  // A successful compaction event without the post-compaction step stays unknown.
  sent.push(await lifecycleRequest(receipts, sessions[1], "primary", messages, 4))
  sent.push(await lifecycleRequest(receipts, sessions[1], "compaction", messages, 5))
  receipts.compaction({ sessionID: sessions[1] })
  const noStep = await lifecycleRequest(receipts, sessions[1], "primary", messages, 6)
  sent.push(noStep)
  assert.equal("stage" in noStep, false)

  // An HTTP 2xx summary and a compaction event for another session do not unlock this one.
  sent.push(await lifecycleRequest(receipts, sessions[2], "primary", messages, 7))
  sent.push(await lifecycleRequest(receipts, sessions[2], "compaction", messages, 8))
  receipts.compaction({ sessionID: sessions[4] })
  receipts.step({ sessionID: sessions[2], first: false })
  const crossSession = await lifecycleRequest(receipts, sessions[2], "primary", messages, 9)
  sent.push(crossSession)
  assert.equal("stage" in crossSession, false)

  // An idle boundary before any resumed call prevents guessing a continuation.
  sent.push(await lifecycleRequest(receipts, sessions[3], "primary", messages, 10))
  sent.push(await lifecycleRequest(receipts, sessions[3], "compaction", messages, 11))
  receipts.compaction({ sessionID: sessions[3] })
  receipts.idle({ sessionID: sessions[3], background: [] })
  receipts.step({ sessionID: sessions[3], first: false })
  const idleBoundary = await lifecycleRequest(receipts, sessions[3], "primary", messages, 12)
  sent.push(idleBoundary)
  assert.equal("stage" in idleBoundary, false)

  // A later first step after idle is a confirmed new-turn boundary.
  receipts.step({ sessionID: sessions[3], first: true })
  const afterIdleStep = await lifecycleRequest(receipts, sessions[3], "primary", messages, 15)
  sent.push(afterIdleStep)
  assert.equal(afterIdleStep.stage, "next_ordinary")
  assert.equal(afterIdleStep.background, false)

  // A later successful compaction event and post-compaction step can recover the stage.
  sent.push(await lifecycleRequest(receipts, sessions[0], "compaction", messages, 13))
  receipts.compaction({ sessionID: sessions[0] })
  receipts.step({ sessionID: sessions[0], first: false })
  const recovered = await lifecycleRequest(receipts, sessions[0], "primary", messages, 14)
  sent.push(recovered)
  assert.equal(recovered.stage, "first_resumed")
  assertRedacted(sent)
})

test("guards queued prompts, background wakes, retries and explicit stages", async () => {
  const receipts = createCompactionReceipts({ now: () => 40, token: tokenCounter() })
  const sent: Record<string, unknown>[] = []

  receipts.prompt({ sessionID, delivery: "immediate" })
  receipts.step({ sessionID, first: true })
  sent.push(await lifecycleRequest(receipts, sessionID, "primary", messages, 1))
  sent.push(await lifecycleRequest(receipts, sessionID, "compaction", messages, 2))
  receipts.compaction({ sessionID })

  // A queued prompt is not a turn boundary while the compacted step continues.
  receipts.prompt({ sessionID, delivery: "queued" })
  receipts.step({ sessionID, first: false })
  const resumed = await lifecycleRequest(receipts, sessionID, "primary", messages, 3, {}, 500)
  sent.push(resumed)
  assert.equal(resumed.stage, "first_resumed")
  // A retried resumed request keeps the same stage without a new boundary.
  const retried = await lifecycleRequest(receipts, sessionID, "primary", messages, 4)
  sent.push(retried)
  assert.equal(retried.stage, "first_resumed")

  // The queued prompt starts the next turn after idle and is marked ordinary.
  receipts.idle({ sessionID, background: [] })
  receipts.step({ sessionID, first: true })
  const queuedNext = await lifecycleRequest(receipts, sessionID, "primary", messages, 5)
  sent.push(queuedNext)
  assert.equal(queuedNext.stage, "next_ordinary")
  assert.equal(queuedNext.background, false)

  // Background work waking the session is not guessed as an ordinary user turn.
  const backgroundSession = "ses_background_wake"
  receipts.prompt({ sessionID: backgroundSession, delivery: "immediate" })
  receipts.step({ sessionID: backgroundSession, first: true })
  sent.push(await lifecycleRequest(receipts, backgroundSession, "primary", messages, 6))
  sent.push(await lifecycleRequest(receipts, backgroundSession, "compaction", messages, 7))
  receipts.compaction({ sessionID: backgroundSession })
  receipts.idle({
    sessionID: backgroundSession,
    background: [{ kind: "shell", sessionID: backgroundSession, shellID: "secret-shell", command: "secret" }],
  })
  receipts.step({ sessionID: backgroundSession, first: true })
  const backgroundWake = await lifecycleRequest(receipts, backgroundSession, "primary", messages, 8)
  sent.push(backgroundWake)
  assert.equal("stage" in backgroundWake, false)
  assert.equal(backgroundWake.background, true)

  // Explicit stage and background metadata are preserved over lifecycle evidence.
  receipts.compaction({ sessionID: backgroundSession })
  receipts.step({ sessionID: backgroundSession, first: false })
  const explicit = await lifecycleRequest(receipts, backgroundSession, "primary", messages, 9, {
    stage: "next_ordinary",
    background: false,
  })
  sent.push(explicit)
  assert.equal(explicit.stage, "next_ordinary")
  assert.equal(explicit.background, false)

  const invalidStage = await lifecycleRequest(receipts, backgroundSession, "primary", messages, 10, {
    stage: "planted stage secret",
  })
  sent.push(invalidStage)
  assert.equal("stage" in invalidStage, false)
  assertRedacted(sent)
})

test("leaves ambiguous repeated compactions and interleaved sessions unclassified", async () => {
  const receipts = createCompactionReceipts({ now: () => 50, token: tokenCounter() })
  const sent: Record<string, unknown>[] = []
  const first = "ses_ambiguous_first"
  const second = "ses_interleaved_second"

  // Interleave two independent sessions through their own compaction cycles.
  receipts.prompt({ sessionID: first, delivery: "immediate" })
  receipts.prompt({ sessionID: second, delivery: "immediate" })
  receipts.step({ sessionID: first, first: true })
  receipts.step({ sessionID: second, first: true })
  sent.push(await lifecycleRequest(receipts, first, "primary", messages, 1))
  sent.push(await lifecycleRequest(receipts, second, "primary", messages, 2))
  sent.push(await lifecycleRequest(receipts, first, "compaction", messages, 3))
  sent.push(await lifecycleRequest(receipts, second, "compaction", messages, 4))
  receipts.compaction({ sessionID: first })
  receipts.step({ sessionID: first, first: false })
  // The second session has no success or step evidence yet.
  const secondPending = await lifecycleRequest(receipts, second, "primary", messages, 5)
  sent.push(secondPending)
  assert.equal("stage" in secondPending, false)
  receipts.compaction({ sessionID: second })
  receipts.step({ sessionID: second, first: false })
  const firstResumed = await lifecycleRequest(receipts, first, "primary", messages, 6)
  const secondResumed = await lifecycleRequest(receipts, second, "primary", messages, 7)
  sent.push(firstResumed)
  sent.push(secondResumed)
  assert.equal(firstResumed.stage, "first_resumed")
  assert.equal(secondResumed.stage, "first_resumed")

  // A second compaction inside the same resumed cycle is ambiguous by position.
  receipts.step({ sessionID: first, first: false })
  sent.push(await lifecycleRequest(receipts, first, "compaction", messages, 8))
  receipts.compaction({ sessionID: first })
  receipts.step({ sessionID: first, first: false })
  const ambiguous = await lifecycleRequest(receipts, first, "primary", messages, 9)
  sent.push(ambiguous)
  assert.equal("stage" in ambiguous, false)

  // A confirmed fresh turn boundary after the ambiguity is still next_ordinary.
  receipts.idle({ sessionID: first, background: [] })
  receipts.prompt({ sessionID: first, delivery: "queued" })
  receipts.step({ sessionID: first, first: true })
  const afterAmbiguity = await lifecycleRequest(receipts, first, "primary", messages, 10)
  sent.push(afterAmbiguity)
  assert.equal(afterAmbiguity.stage, "next_ordinary")
  assert.equal(afterAmbiguity.background, false)
  assertRedacted(sent)
})

test("a queued prompt without an admitted start does not relabel a continuation", async () => {
  const receipts = createCompactionReceipts({ now: () => 60, token: tokenCounter() })
  const sent: Record<string, unknown>[] = []
  receipts.prompt({ sessionID, delivery: "immediate" })
  receipts.step({ sessionID, first: true })
  sent.push(await lifecycleRequest(receipts, sessionID, "primary", messages, 1))
  sent.push(await lifecycleRequest(receipts, sessionID, "compaction", messages, 2))
  receipts.compaction({ sessionID })
  receipts.prompt({ sessionID, delivery: { mode: "queue" } })
  receipts.step({ sessionID, first: false })
  const resumed = await lifecycleRequest(receipts, sessionID, "primary", messages, 3)
  sent.push(resumed)
  assert.equal(resumed.stage, "first_resumed")
  receipts.step({ sessionID, first: false })
  const continuation = await lifecycleRequest(receipts, sessionID, "primary", messages, 4)
  sent.push(continuation)
  assert.equal("stage" in continuation, false)
  assert.equal("background" in continuation, false)

  // Without a fresh first step, an idle boundary does not admit the queued turn.
  receipts.idle({ sessionID, background: [] })
  const unadmitted = await lifecycleRequest(receipts, sessionID, "primary", messages, 5)
  sent.push(unadmitted)
  assert.equal("stage" in unadmitted, false)
  assertRedacted(sent)
})
