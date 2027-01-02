import assert from "node:assert/strict"
import test from "node:test"
import { keepFreeAtBudgetCap } from "./plugins/local-routing/free-budget-fallback.ts"
import { FREE_REPO_MODEL } from "./plugins/local-routing/task-signals.ts"

const endpoint = "http://127.0.0.1:4412/v1/chat/completions"
const budget = "Budget has been exceeded! Current cost: 250.0, Max budget: 250.0"
function request(url = endpoint, model = "work", auth = "Bearer fixture-only") {
  return new Request(url, {
    method: "POST",
    headers: { authorization: auth, "content-type": "application/json",
      "x-local-task": "fixture-task", "x-local-outcome": "check_failed_after_repair", "x-local-outcome-id": "fixture-outcome" },
    body: JSON.stringify({ model, stream: true, messages: [{ role: "user", content: "Synthetic fixture." }] }),
  })
}
function error(status: number, type = "budget_exceeded", message = budget) {
  return Response.json({ error: { code: String(status), type, param: null, message } }, { status })
}

test("replays a confirmed key-budget denial once to the same origin and scoped key", async () => {
  let count = 0
  const hooks = keepFreeAtBudgetCap(async (url, init) => {
    count++
    assert.equal(url, endpoint)
    assert.equal(init?.redirect, "error")
    const headers = new Headers(init?.headers)
    assert.equal(headers.get("authorization"), "Bearer fixture-only")
    assert.equal(headers.get("x-local-task"), "fixture-task")
    assert.equal(headers.get("x-local-outcome"), null)
    assert.equal(headers.get("x-local-outcome-id"), null)
    assert.equal(headers.get("x-local-fallback"), "budget")
    const body = JSON.parse(String(init?.body))
    assert.equal(body.model, FREE_REPO_MODEL)
    assert.equal(body.stream, true)
    assert.deepEqual(body.messages, [{ role: "user", content: "Synthetic fixture." }])
    return Response.json({ done: true })
  })
  const original = request()
  hooks.remember(original)
  assert.deepEqual(await (await hooks.retry(original, error(422)))?.json(), { done: true })
  assert.equal(await hooks.retry(original, error(422)), undefined)
  assert.equal(count, 1)
})

test("passes through authentication, throttling, and upstream provider errors", async () => {
  const hooks = keepFreeAtBudgetCap(async () => { throw new Error("Unexpected retry") })
  for (const failure of [
    error(401), error(403), error(429, "rate_limit_exceeded"),
    error(429, "budget_exceeded", "Provider quota exhausted."), error(500), new Response("error", { status: 422 }),
  ]) {
    const original = request()
    hooks.remember(original)
    assert.equal(await hooks.retry(original, failure), undefined)
    assert.equal(failure.bodyUsed, false)
  }
})

test("skips unauthenticated, remote, and concrete-model requests", async () => {
  let count = 0
  const hooks = keepFreeAtBudgetCap(async () => { count++; return Response.json({ done: true }) })
  for (const original of [request(endpoint, "work", ""), request("https://example.com/v1/chat/completions"),
    request(endpoint, FREE_REPO_MODEL)]) {
    hooks.remember(original)
    assert.equal(await hooks.retry(original, error(422)), undefined)
  }
  assert.equal(count, 0)
})

test("auto retries a confirmed budget denial with the same scoped key", async () => {
  let count = 0
  const hooks = keepFreeAtBudgetCap(async (_url, init) => {
    count++
    assert.equal(new Headers(init?.headers).get("authorization"), "Bearer fixture-only")
    assert.equal(JSON.parse(String(init?.body)).model, FREE_REPO_MODEL)
    return Response.json({ done: true })
  })
  const original = request(endpoint, "auto")
  hooks.remember(original)
  assert.deepEqual(await (await hooks.retry(original, error(422)))?.json(), { done: true })
  assert.equal(count, 1)
})

test("a budget denial cannot replay an admitted owned provider operation", async () => {
  let count = 0
  const hooks = keepFreeAtBudgetCap(async () => { count++; return Response.json({ done: true }) })
  const original = request(endpoint, "auto")
  original.headers.set("x-opencode-owned-operation", "fixture-operation")
  hooks.remember(original)
  assert.equal(await hooks.retry(original, error(422)), undefined)
  assert.equal(count, 0)
})
