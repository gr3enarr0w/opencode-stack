import { createHash, randomUUID } from "node:crypto"
import { LOCAL_LITELLM_ORIGIN } from "./task-signals.ts"

export const RECEIPT_FILE = "compaction.jsonl"
const MAX_SESSIONS = 256
const MAX_BODY_CHARS = 4 * 1024 * 1024
const MAX_MESSAGES = 2048
const ALIASES = new Set(["auto", "work"])
const KINDS = new Set(["primary", "compaction", "background", "summary", "title", "generate", "helper", "resume"])
const STAGES = new Set(["last_ordinary", "summary", "compaction", "resume", "first_resumed",
  "next_ordinary", "background"])

type RequestInput = {
  sessionID: string
  kind: unknown
  stage?: unknown
  background?: unknown
  model: { id: string }
  request: Request
}

type ResponseInput = {
  request: Request
  response: Response
}

type Reference = {
  messages: string[] | null
  count: number
  tools: string | null
}

type Pending = {
  session: string
  id: string
  started: number
}

type Structure = {
  messages: number | null
  tools: number | null
  shared: number | null
  reference: number | null
  toolsMatch: boolean | null
}

function digest(value: string) {
  return createHash("sha256").update(value).digest("hex")
}

function canonical(value: unknown): string {
  if (value === null || typeof value !== "object") return JSON.stringify(value) ?? "null"
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`
  const record = value as Record<string, unknown>
  return `{${Object.keys(record).sort().map((key) =>
    `${JSON.stringify(key)}:${canonical(record[key])}`).join(",")}}`
}

function safeKind(value: unknown) {
  return typeof value === "string" && KINDS.has(value) ? value : null
}

function safeStage(value: unknown) {
  return typeof value === "string" && STAGES.has(value) ? value : null
}

function opaqueToken(namespace: string, value: string) {
  return digest(`${namespace}:${value}`)
}

function dispatchToken(headers: Headers) {
  const raw = headers.get("x-local-dispatch")
  const identifier = /^(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$/
  return raw && identifier.test(raw) ? opaqueToken("dispatch", raw) : null
}

function commonPrefix(left: string[], right: string[]) {
  const limit = Math.min(left.length, right.length)
  let index = 0
  while (index < limit && left[index] === right[index]) index++
  return index
}

async function requestBody(request: Request): Promise<Record<string, unknown> | undefined> {
  try {
    const text = await request.clone().text()
    if (!text || text.length > MAX_BODY_CHARS) return undefined
    const parsed = JSON.parse(text)
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? parsed as Record<string, unknown> : undefined
  } catch {
    return undefined
  }
}

async function inspect(request: Request, reference: Reference | undefined): Promise<{
  structure: Structure
  reference?: Reference
}> {
  const empty: Structure = { messages: null, tools: null, shared: null, reference: reference?.count ?? null, toolsMatch: null }
  try {
    const body = await requestBody(request)
    if (!body) return { structure: empty }
    const rawMessages = body.messages
    let count: number | null = null
    let digests: string[] | null = null
    if (Array.isArray(rawMessages)) {
      count = rawMessages.length
      if (rawMessages.length <= MAX_MESSAGES) {
        digests = rawMessages.map((message) => digest(canonical(message)))
      }
    }
    const rawTools = body.tools
    let tools: number | null = null
    let toolDigest: string | null = null
    if (Array.isArray(rawTools)) {
      tools = rawTools.length
      toolDigest = digest(canonical(rawTools))
    }
    return {
      structure: {
        messages: count,
        tools,
        shared: reference?.messages && digests ? commonPrefix(reference.messages, digests) : null,
        reference: reference?.count ?? null,
        toolsMatch: reference?.tools && toolDigest ? reference.tools === toolDigest : null,
      },
      reference: digests ? { messages: digests, count: digests.length, tools: toolDigest } : undefined,
    }
  } catch {
    return { structure: empty }
  }
}

export function createCompactionReceipts(options: {
  now?: () => number
  token?: () => string
} = {}) {
  const now = options.now ?? Date.now
  const token = options.token ?? randomUUID
  const references = new Map<string, Reference>()
  const pending = new WeakMap<Request, Pending>()

  function rememberReference(key: string, reference: Reference) {
    references.delete(key)
    references.set(key, reference)
    while (references.size > MAX_SESSIONS) {
      const oldest = references.keys().next().value
      if (oldest === undefined) break
      references.delete(oldest)
    }
  }

  return {
    async request(input: RequestInput): Promise<Record<string, unknown> | undefined> {
      if (!input || typeof input.sessionID !== "string" || !input.sessionID) return undefined
      if (!input.model || typeof input.model.id !== "string" || !ALIASES.has(input.model.id)) return undefined
      if (!input.request || typeof input.request.url !== "string") return undefined
      let target: URL
      try {
        target = new URL(input.request.url)
      } catch {
        return undefined
      }
      if (target.origin !== LOCAL_LITELLM_ORIGIN || !target.pathname.startsWith("/v1/")) return undefined

      let identifier: string
      try {
        identifier = String(token())
      } catch {
        identifier = randomUUID()
      }
      const sessionKey = opaqueToken("session", input.sessionID)
      const id = opaqueToken("request", identifier)
      const started = now()
      pending.set(input.request, { session: sessionKey, id, started })

      const alias = input.model.id
      const kind = safeKind(input.kind)
      const stage = safeStage(input.stage)
      const background = typeof input.background === "boolean" ? input.background : undefined
      const reference = references.get(sessionKey)
      const inspected = await inspect(input.request, reference)
      const structure = inspected.structure
      const primaryCall = kind === "primary" || kind === "background" || kind === "resume"
        || stage === "last_ordinary" || stage === "first_resumed"
        || stage === "next_ordinary" || stage === "background"
      if (primaryCall && inspected.reference) {
        rememberReference(sessionKey, inspected.reference)
      }

      const receipt: Record<string, unknown> = {
        event: "request",
        at: new Date(started).toISOString(),
        session: sessionKey,
        id,
        dispatch: dispatchToken(input.request.headers),
        alias,
        kind,
        messages: structure.messages,
        tools: structure.tools,
        shared_messages: structure.shared,
        reference_messages: structure.reference,
        tools_match: structure.toolsMatch,
      }
      if (stage !== null) receipt.stage = stage
      if (background !== undefined) receipt.background = background
      return receipt
    },

    async response(input: ResponseInput): Promise<Record<string, unknown> | undefined> {
      if (!input || !input.request) return undefined
      const record = pending.get(input.request)
      if (!record) return undefined
      pending.delete(input.request)
      const status = Number.isInteger(input.response?.status)
        && input.response.status >= 100 && input.response.status <= 599
        ? input.response.status : null
      const completed = now()
      const elapsed = Math.max(0, completed - record.started)
      return {
        event: "response",
        at: new Date(completed).toISOString(),
        session: record.session,
        id: record.id,
        status,
        latency_ms: Number.isFinite(elapsed) ? Math.round(elapsed * 1000) / 1000 : null,
      }
    },
  }
}
