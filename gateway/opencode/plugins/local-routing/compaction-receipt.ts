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
  unused?: unknown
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

type Cycle = {
  summarySeen: boolean
  success: boolean
  postCompactionStep: boolean
  promptBoundarySerial: number | null
  idleAfterSummary: boolean
  unattributedStepAfterSummary: boolean
  resumed: boolean
  resumedTurnSerial: number | null
  continuedAfterResumed: boolean
  next: boolean
  nextTurnSerial: number | null
  continuedAfterNext: boolean
  ambiguous: boolean
}

type SessionState = {
  turnSerial: number
  promptAwaitingStart: boolean
  queuedPending: boolean
  background: boolean | null
  backgroundWake: boolean
  cycle: Cycle | null
}

const PRIMARY_KINDS = new Set([
  "primary", "resume", "ordinary", "next_ordinary", "last_ordinary", "first_resumed",
])
const SUMMARY_STAGES = new Set(["summary", "compaction"])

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

function emptyCycle(): Cycle {
  return {
    summarySeen: false,
    success: false,
    postCompactionStep: false,
    promptBoundarySerial: null,
    idleAfterSummary: false,
    unattributedStepAfterSummary: false,
    resumed: false,
    resumedTurnSerial: null,
    continuedAfterResumed: false,
    next: false,
    nextTurnSerial: null,
    continuedAfterNext: false,
    ambiguous: false,
  }
}

function queuedDelivery(delivery: unknown): boolean {
  const inspect = (value: unknown, depth: number): boolean => {
    if (typeof value === "string") {
      return /(?:^|[^a-z])(?:queue|queued|enqueue|defer|deferred|pending|wait)(?:[^a-z]|$)/i.test(value)
    }
    if (!value || typeof value !== "object" || depth >= 2) return false
    if (Array.isArray(value)) return value.some((item) => inspect(item, depth + 1))
    for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
      if (typeof item === "boolean" && /^(?:queue|queued|pending|deferred)$/i.test(key)) {
        if (item) return true
        continue
      }
      if (/^(?:kind|mode|type|state|status|when|delivery)$/i.test(key) && inspect(item, depth + 1)) {
        return true
      }
    }
    return false
  }
  try {
    return inspect(delivery, 0)
  } catch {
    return false
  }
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
  const states = new Map<string, SessionState>()
  const pending = new WeakMap<Request, Pending>()
  const recorded = new WeakMap<Request, Record<string, unknown>>()

  function rememberReference(key: string, reference: Reference) {
    references.delete(key)
    references.set(key, reference)
    while (references.size > MAX_SESSIONS) {
      const oldest = references.keys().next().value
      if (oldest === undefined) break
      references.delete(oldest)
    }
  }

  function sessionKey(sessionID: unknown) {
    return typeof sessionID === "string" && sessionID ? opaqueToken("session", sessionID) : null
  }

  function stateFor(key: string) {
    let state = states.get(key)
    if (state) {
      states.delete(key)
      states.set(key, state)
      return state
    }
    state = {
      turnSerial: 0,
      promptAwaitingStart: false,
      queuedPending: false,
      background: null,
      backgroundWake: false,
      cycle: null,
    }
    states.set(key, state)
    while (states.size > MAX_SESSIONS) {
      const oldest = states.keys().next().value
      if (oldest === undefined) break
      states.delete(oldest)
    }
    return state
  }

  function startSummary(state: SessionState) {
    let cycle = state.cycle
    if (!cycle || cycle.next || cycle.promptBoundarySerial !== null) {
      cycle = state.cycle = emptyCycle()
    } else if (cycle.resumed) {
      // Another compaction after a resumed request cannot be classified by
      // position; keep the earlier stage evidence and mark the later one unknown.
      cycle.ambiguous = true
    }
    cycle.summarySeen = true
    cycle.success = false
    cycle.postCompactionStep = false
    cycle.promptBoundarySerial = null
    cycle.idleAfterSummary = false
    cycle.unattributedStepAfterSummary = false
    return cycle
  }

  function rememberSuccessfulCompaction(key: string) {
    const state = stateFor(key)
    let cycle = state.cycle
    if (!cycle || cycle.next) cycle = state.cycle = emptyCycle()
    cycle.summarySeen = true
    cycle.success = true
  }

  function confirmBoundary(state: SessionState) {
    const cycle = state.cycle
    if (cycle && !cycle.next) cycle.promptBoundarySerial = state.turnSerial
  }

  function classifyPrimary(state: SessionState) {
    const cycle = state.cycle
    if (!cycle || (!cycle.summarySeen && !cycle.success)) {
      return state.backgroundWake ? { background: true } : {}
    }
    if (state.promptAwaitingStart) {
      return {}
    }
    if (cycle.next && cycle.nextTurnSerial !== null) {
      if (state.turnSerial === cycle.nextTurnSerial && !cycle.continuedAfterNext) {
        return { stage: "next_ordinary", background: false }
      }
      return {}
    }
    if (cycle.promptBoundarySerial !== null) {
      const serial = cycle.promptBoundarySerial
      if (!(cycle.resumed && cycle.resumedTurnSerial === serial)) {
        cycle.next = true
        cycle.nextTurnSerial = serial
        cycle.continuedAfterNext = false
        return { stage: "next_ordinary", background: false }
      }
    }
    if (cycle.ambiguous) {
      return state.backgroundWake ? { background: true } : {}
    }
    if (cycle.idleAfterSummary || cycle.unattributedStepAfterSummary) {
      return state.backgroundWake ? { background: true } : {}
    }
    if (state.backgroundWake) return { background: true }
    if (cycle.success && cycle.postCompactionStep) {
      if (cycle.resumed) {
        if (cycle.continuedAfterResumed) return {}
        return { stage: "first_resumed" }
      }
      cycle.resumed = true
      cycle.resumedTurnSerial = state.turnSerial
      cycle.continuedAfterResumed = false
      return { stage: "first_resumed" }
    }
    return state.backgroundWake ? { background: true } : {}
  }

  return {
    prompt(input: { sessionID?: unknown; delivery?: unknown } = {}) {
      const key = sessionKey(input?.sessionID)
      if (!key) return
      const state = stateFor(key)
      if (queuedDelivery(input.delivery)) {
        // A queued prompt is not a turn boundary yet. It is admitted with a
        // later step; never mark it as a boundary when it is submitted.
        state.queuedPending = true
        return
      }
      state.turnSerial += 1
      state.promptAwaitingStart = true
      state.queuedPending = false
      state.background = false
      state.backgroundWake = false
    },

    step(input: { sessionID?: unknown; first?: unknown } = {}) {
      const key = sessionKey(input?.sessionID)
      if (!key) return
      const state = stateFor(key)
      const cycle = state.cycle
      if (input.first === true) {
        if (state.background === true) {
          state.backgroundWake = true
          state.promptAwaitingStart = false
          if (cycle && !cycle.next) cycle.unattributedStepAfterSummary = true
          return
        }
        if (state.promptAwaitingStart) {
          state.promptAwaitingStart = false
          state.backgroundWake = false
          confirmBoundary(state)
          return
        }
        if (state.queuedPending) {
          state.queuedPending = false
          state.turnSerial += 1
          state.backgroundWake = false
          confirmBoundary(state)
          return
        }
        // `first` is true only for the first step since new input after idle.
        state.turnSerial += 1
        if (cycle && !cycle.next) confirmBoundary(state)
        return
      }
      if (input.first !== false) return
      if (!cycle) return
      if (cycle.next) {
        cycle.continuedAfterNext = true
        return
      }
      if (cycle.ambiguous) return
      if (!cycle.resumed) {
        if (cycle.idleAfterSummary || cycle.unattributedStepAfterSummary
            || cycle.promptBoundarySerial !== null) return
        // OpenCode repeats experimental.step right after an in-step compaction.
        if (cycle.summarySeen) cycle.postCompactionStep = true
      } else {
        cycle.continuedAfterResumed = true
      }
    },

    idle(input: { sessionID?: unknown; background?: unknown } = {}) {
      const key = sessionKey(input?.sessionID)
      if (!key) return
      const state = stateFor(key)
      const background = Array.isArray(input.background) ? input.background.length > 0 : null
      state.background = background
      state.backgroundWake = false
      state.promptAwaitingStart = false
      const cycle = state.cycle
      if (cycle && !cycle.next) {
        cycle.idleAfterSummary = true
      }
    },

    compaction(input: { sessionID?: unknown } = {}) {
      const key = sessionKey(input?.sessionID)
      if (!key) return
      rememberSuccessfulCompaction(key)
    },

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
      const key = opaqueToken("session", input.sessionID)
      const id = opaqueToken("request", identifier)
      const started = now()

      const alias = input.model.id
      const kind = safeKind(input.kind)
      const stageProvided = input.stage !== undefined && input.stage !== null
      let stage = safeStage(input.stage)
      let background = typeof input.background === "boolean" ? input.background : undefined
      const summaryRequest = kind === "compaction" || kind === "summary"
        || (stage !== null && SUMMARY_STAGES.has(stage))
      if (summaryRequest) {
        startSummary(stateFor(key))
      } else if (!stageProvided && PRIMARY_KINDS.has(kind ?? "")) {
        const inferred = classifyPrimary(stateFor(key))
        if (inferred.stage !== undefined) stage = inferred.stage
        if (background === undefined && inferred.background !== undefined) {
          background = inferred.background
        }
      }
      pending.set(input.request, { session: key, id, started })

      const reference = references.get(key)
      const inspected = await inspect(input.request, reference)
      const structure = inspected.structure
      const primaryCall = kind === "primary" || kind === "background" || kind === "resume"
        || stage === "last_ordinary" || stage === "first_resumed"
        || stage === "next_ordinary" || stage === "background"
      if (primaryCall && inspected.reference) {
        rememberReference(key, inspected.reference)
      }

      const receipt: Record<string, unknown> = {
        event: "request",
        at: new Date(started).toISOString(),
        session: key,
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
      if (typeof input.unused === "boolean") receipt.unused = input.unused
      recorded.set(input.request, { ...receipt })
      return receipt
    },

    async fallback(input: {
      original: Request
      request: Request
      response: Response
      started?: unknown
      completed?: unknown
    }): Promise<Record<string, unknown>[] | undefined> {
      if (!input?.original || !input.request || !input.response) return undefined
      const previous = recorded.get(input.original)
      if (!previous) return undefined
      let identifier: string
      try {
        identifier = String(token())
      } catch {
        identifier = randomUUID()
      }
      const id = opaqueToken("request", identifier)
      const started = typeof input.started === "number" && Number.isFinite(input.started)
        ? input.started : now()
      const completed = typeof input.completed === "number" && Number.isFinite(input.completed)
        ? input.completed : now()
      const elapsed = Math.max(0, completed - started)
      const status = Number.isInteger(input.response.status)
        && input.response.status >= 100 && input.response.status <= 599
        ? input.response.status : null
      return [
        {
          ...previous,
          event: "request",
          at: new Date(started).toISOString(),
          session: previous.session,
          id,
          dispatch: dispatchToken(input.request.headers),
        },
        {
          event: "response",
          at: new Date(completed).toISOString(),
          session: previous.session,
          id,
          status,
          latency_ms: Number.isFinite(elapsed) ? Math.round(elapsed * 1000) / 1000 : null,
        },
      ]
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
