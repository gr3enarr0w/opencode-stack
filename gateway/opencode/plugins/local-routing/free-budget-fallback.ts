import { randomUUID } from "node:crypto"
import { FREE_REPO_MODEL, LOCAL_LITELLM_ORIGIN } from "./task-signals.ts"

const chatPath = "/v1/chat/completions"
const maxErrorBytes = 16_384

function eligible(request: Request) {
  const target = new URL(request.url)
  return target.origin === LOCAL_LITELLM_ORIGIN && target.pathname === chatPath &&
    target.search === "" && request.method === "POST" &&
    !request.headers.has("x-opencode-owned-operation") &&
    /^Bearer [^\s]+$/i.test(request.headers.get("authorization") ?? "") &&
    /^application\/json(?:\s*;|$)/i.test(request.headers.get("content-type") ?? "")
}

async function nativeBudgetRejection(response: Response) {
  if (response.redirected || (response.url && new URL(response.url).origin !== LOCAL_LITELLM_ORIGIN)) return false
  if (response.status !== 422 && response.status !== 429) return false
  if (!/^application\/json(?:\s*;|$)/i.test(response.headers.get("content-type") ?? "")) return false
  const reader = response.clone().body?.getReader()
  if (!reader) return false
  try {
    const chunks = []
    let size = 0
    for (;;) {
      const chunk = await reader.read()
      if (chunk.done) break
      size += chunk.value.byteLength
      if (size > maxErrorBytes) return false
      chunks.push(chunk.value)
    }
    const raw = new Uint8Array(size)
    let offset = 0
    for (const chunk of chunks) {
      raw.set(chunk, offset)
      offset += chunk.byteLength
    }
    const body = JSON.parse(new TextDecoder().decode(raw))
    const error = body?.error
    return error?.type === "budget_exceeded" && String(error.code) === String(response.status) &&
      error.param === null && typeof error.message === "string" &&
      error.message.startsWith("Budget has been exceeded!")
  } catch {
    return false
  } finally {
    void reader.cancel().catch(() => {})
  }
}

export function keepFreeAtBudgetCap(
  send: typeof fetch = fetch,
  observe?: (attempt: {
    source: Request
    request: Request
    response: Response
    started: number
    completed: number
  }) => void | Promise<void>,
) {
  const originals = new WeakMap<Request, Request>()

  return {
    remember(request: Request) {
      if (eligible(request)) originals.set(request, request.clone())
    },

    async retry(request: Request, response: Response) {
      const original = originals.get(request)
      originals.delete(request)
      if (!original) return undefined
      try {
        if (!await nativeBudgetRejection(response) || original.signal.aborted) return undefined
        const payload = await original.json()
        if (!["work", "auto"].includes(payload?.model)) return undefined
        payload.model = FREE_REPO_MODEL
        const headers = new Headers(original.headers)
        headers.delete("content-length")
        headers.delete("x-local-outcome")
      headers.delete("x-local-outcome-id")
        headers.set("x-local-fallback", "budget")
        if (headers.has("x-local-dispatch")) headers.set("x-local-dispatch", randomUUID())
        const body = JSON.stringify(payload)
        const replacementRequest = new Request(original.url, {
          method: "POST",
          headers,
          body,
          signal: original.signal,
          redirect: "error",
        })
        const started = Date.now()
        const replacement = await send(original.url, {
          method: "POST",
          headers,
          body,
          signal: original.signal,
          redirect: "error",
        })
        const completed = Date.now()
        if (observe) {
          try {
            await observe({ source: request, request: replacementRequest,
              response: replacement, started, completed })
          } catch {
            // Diagnostic receipts must not disturb the fallback response.
          }
        }
        void response.body?.cancel().catch(() => {})
        return replacement
      } catch {
        return undefined
      } finally {
        if (!original.bodyUsed) void original.body?.cancel().catch(() => {})
      }
    },
  }
}
