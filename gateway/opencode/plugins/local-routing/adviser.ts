import { createHash } from "node:crypto"

export const adviserInput = {
  type: "object",
  additionalProperties: false,
  required: ["decision", "constraints", "facts", "reason"],
  properties: {
    decision: { type: "string", minLength: 1, maxLength: 2000 },
    constraints: {
      type: "array",
      maxItems: 16,
      items: { type: "string", minLength: 1, maxLength: 600 },
    },
    facts: {
      type: "array",
      minItems: 2,
      maxItems: 16,
      items: { type: "string", minLength: 1, maxLength: 600 },
    },
    reason: {
      type: "string",
      enum: ["conflicting_evidence", "consequential_tradeoff"],
    },
  },
} as const

type AdviceInput = {
  decision: string
  constraints: string[]
  facts: string[]
  reason: "conflicting_evidence" | "consequential_tradeoff"
}
type AdviceContent = { recommendation: string; evidence: string[] }
type Entries = Map<string, Promise<string>>
type UnknownRecord = Record<string, unknown>

const UNAVAILABLE = "Advice unavailable. Disclose unresolved decision..."
const MAX_DECISION_LENGTH = 2000
const MAX_ITEM_LENGTH = 600
const MAX_ITEMS = 16
const MAX_RECOMMENDATION_LENGTH = 4000
const MAX_ENTRIES_PER_SESSION = 128
const MAX_SESSIONS = 256
const SYSTEM_GUIDANCE =
  "You are a read-only adviser. Do not call tools or take actions. Return only one JSON object with exactly two keys: recommendation (a concise string) and evidence (a non-empty array of strings). Each evidence item must be copied verbatim from the supplied facts. Do not include markdown or any other text."
const SECRET_PATTERNS = [
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/i,
  /\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}\b/,
  /\bgh[pousr]_[A-Za-z0-9]{20,}\b/,
  /\bAKIA[0-9A-Z]{16}\b/,
  /\bxox[baprs]-[A-Za-z0-9-]{10,}\b/,
  /\bBearer\s+[A-Za-z0-9._~+/=-]{12,}\b/i,
  /\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|token)\s*[:=]\s*["']?[^\s"']{6,}/i,
  /https?:\/\/[^/\s:@]+:[^/\s@]+@/i,
]

const isRecord = (value: unknown): value is UnknownRecord =>
  typeof value === "object" && value !== null && !Array.isArray(value)
const cleanText = (value: string): string => value.replace(/\s+/g, " ").trim()
const containsSecret = (value: string): boolean =>
  SECRET_PATTERNS.some((pattern) => pattern.test(value))
const normalKey = (value: string): string => cleanText(value).toLowerCase()
const exactKey = (value: string): string => cleanText(value)

function normalizeList(value: unknown, allowEmpty: boolean): string[] | null {
  if (!Array.isArray(value)) return null
  if (value.length > MAX_ITEMS) return null
  if (!allowEmpty && value.length === 0) return null
  const seen = new Set<string>()
  const result: string[] = []
  for (const item of value) {
    if (typeof item !== "string") return null
    const cleaned = cleanText(item)
    if (!cleaned || cleaned.length > MAX_ITEM_LENGTH || containsSecret(cleaned)) return null
    const key = exactKey(cleaned)
    if (!seen.has(key)) {
      seen.add(key)
      result.push(cleaned)
    }
  }
  return result.sort((a, b) => {
    const ak = normalKey(a)
    const bk = normalKey(b)
    return ak < bk ? -1 : ak > bk ? 1 : a < b ? -1 : a > b ? 1 : 0
  })
}

function validateInput(value: unknown): AdviceInput | null {
  if (!isRecord(value)) return null
  const keys = Object.keys(value)
  if (
    keys.length !== 4 ||
    !["decision", "constraints", "facts", "reason"].every((key) => keys.includes(key))
  ) return null
  if (typeof value.decision !== "string") return null
  const decision = cleanText(value.decision)
  if (!decision || decision.length > MAX_DECISION_LENGTH || containsSecret(decision)) return null
  if (value.reason !== "conflicting_evidence" && value.reason !== "consequential_tradeoff") return null
  const constraints = normalizeList(value.constraints, true)
  const facts = normalizeList(value.facts, false)
  if (!constraints || !facts || facts.length < 2) return null
  return { decision, constraints, facts, reason: value.reason }
}

function makeKey(input: AdviceInput): string {
  const normalized = [normalKey(input.decision), input.constraints.map(exactKey), input.facts.map(exactKey)]
  return createHash("sha256").update(JSON.stringify(normalized)).digest("hex")
}

function validateAdviceContent(content: string, facts: string[]): string | null {
  let parsed: unknown
  try {
    parsed = JSON.parse(content)
  } catch {
    return null
  }
  if (!isRecord(parsed)) return null
  const keys = Object.keys(parsed)
  if (keys.length !== 2 || !keys.includes("recommendation") || !keys.includes("evidence")) return null
  if (typeof parsed.recommendation !== "string") return null
  const recommendation = parsed.recommendation.trim()
  if (
    !recommendation ||
    recommendation.length > MAX_RECOMMENDATION_LENGTH ||
    containsSecret(recommendation)
  ) return null
  if (!Array.isArray(parsed.evidence) || parsed.evidence.length === 0) return null
  if (parsed.evidence.length > facts.length) return null
  const factSet = new Set(facts)
  const used = new Set<string>()
  const evidence: string[] = []
  for (const item of parsed.evidence) {
    if (typeof item !== "string") return null
    const cleaned = cleanText(item)
    if (
      !cleaned ||
      cleaned !== item.trim() ||
      containsSecret(cleaned) ||
      !factSet.has(cleaned) ||
      used.has(cleaned)
    ) return null
    used.add(cleaned)
    evidence.push(cleaned)
  }
  const normalized: AdviceContent = { recommendation, evidence }
  return JSON.stringify(normalized)
}

function validateOpenAiResponse(response: unknown, facts: string[]): string | null {
  if (!isRecord(response)) return null
  if (!Array.isArray(response.choices) || response.choices.length !== 1) return null
  const choice = response.choices[0]
  if (!isRecord(choice) || choice.finish_reason !== "stop") return null
  const message = choice.message
  if (!isRecord(message)) return null
  if (message.function_call !== undefined && message.function_call !== null) return null
  if (
    message.tool_calls !== undefined &&
    message.tool_calls !== null &&
    !(Array.isArray(message.tool_calls) && message.tool_calls.length === 0)
  ) return null
  if (typeof message.content !== "string") return null
  return validateAdviceContent(message.content, facts)
}

function buildRequestBody(input: AdviceInput): object {
  const constraints =
    input.constraints.length > 0
      ? input.constraints.map((item) => `- ${item}`).join("\n")
      : "- (none)"
  const facts = input.facts.map((item) => `- ${item}`).join("\n")
  return {
    messages: [
      { role: "system", content: SYSTEM_GUIDANCE },
      { role: "user", content: `Decision: ${input.decision}\nConstraints:\n${constraints}\nFacts:\n${facts}` },
    ],
    stream: false,
    max_tokens: 512,
  }
}

export function createAdviser(): {
  consult: (sessionID: string, input: unknown, send: (body: object) => Promise<unknown>) => Promise<string>
  restore: (sessionID: string, messages: unknown[]) => void
  cleanup: (sessionID: string) => void
} {
  const sessions = new Map<string, Entries>()

  function getSession(sessionID: string, create: boolean): Entries | undefined {
    const existing = sessions.get(sessionID)
    if (existing) {
      sessions.delete(sessionID)
      sessions.set(sessionID, existing)
      return existing
    }
    if (!create || sessions.size >= MAX_SESSIONS) return undefined
    const created: Entries = new Map()
    sessions.set(sessionID, created)
    return created
  }

  function consult(
    sessionID: string,
    input: unknown,
    send: (body: object) => Promise<unknown>,
  ): Promise<string> {
    try {
      if (
        typeof sessionID !== "string" ||
        !cleanText(sessionID) ||
        sessionID.length > 256 ||
        typeof send !== "function"
      ) return Promise.resolve(UNAVAILABLE)
      const normalized = validateInput(input)
      if (!normalized) return Promise.resolve(UNAVAILABLE)
      const session = getSession(sessionID, true)
      if (!session) return Promise.resolve(UNAVAILABLE)
      const key = makeKey(normalized)
      const existing = session.get(key)
      if (existing) return existing
      if (session.size >= MAX_ENTRIES_PER_SESSION) return Promise.resolve(UNAVAILABLE)
      let sent: Promise<unknown>
      try {
        sent = Promise.resolve(send(buildRequestBody(normalized)))
      } catch {
        sent = Promise.reject(new Error("invalid advice"))
      }
      const promise = sent
        .then((response) => validateOpenAiResponse(response, normalized.facts) ?? UNAVAILABLE)
        .catch(() => UNAVAILABLE)
      session.set(key, promise)
      return promise
    } catch {
      return Promise.resolve(UNAVAILABLE)
    }
  }

  function restore(sessionID: string, messages: unknown[]): void {
    try {
      if (
        typeof sessionID !== "string" ||
        !cleanText(sessionID) ||
        sessionID.length > 256 ||
        !Array.isArray(messages)
      ) return
      const calls: Array<{ id: string; input: unknown }> = []
      const results = new Map<string, unknown>()
      for (const message of messages) {
        if (!isRecord(message) || !Array.isArray(message.content)) continue
        for (const raw of message.content) {
          if (!isRecord(raw) || typeof raw.toolCallId !== "string") continue
          if (message.role === "assistant" && raw.type === "tool-call" && raw.toolName === "consult_adviser") {
            calls.push({ id: raw.toolCallId, input: raw.input })
          } else if (
            message.role === "tool" &&
            raw.type === "tool-result" &&
            (raw.toolName === undefined || raw.toolName === "consult_adviser")
          ) {
            const output = isRecord(raw.output) ? raw.output : null
            results.set(raw.toolCallId, output ? output.value : undefined)
          }
        }
      }
      if (calls.length === 0) return
      const session = getSession(sessionID, true)
      if (!session) return
      for (const call of calls) {
        const normalized = validateInput(call.input)
        if (!normalized) continue
        const key = makeKey(normalized)
        if (session.has(key) || session.size >= MAX_ENTRIES_PER_SESSION) continue
        const value = results.get(call.id)
        let promise = Promise.resolve(UNAVAILABLE)
        if (
          typeof value === "string" &&
          value !== UNAVAILABLE &&
          !cleanText(value).toLowerCase().startsWith("advice unavailable")
        ) {
          if (validateAdviceContent(value, normalized.facts) !== null) promise = Promise.resolve(value)
        }
        session.set(key, promise)
      }
    } catch {
      return
    }
  }

  function cleanup(sessionID: string): void {
    if (typeof sessionID !== "string") return
    sessions.delete(sessionID)
  }

  return { consult, restore, cleanup }
}

// The personal Forge gateway serves SSE only. Return the same bounded result
// shape as the normal adviser, retaining the original evidence validation.
export async function readForgeAdvice(response: Response) {
  if (!response.ok || !response.body || !response.headers.get("content-type")?.startsWith("text/event-stream"))
    throw new Error("Invalid adviser response")
  const reader = response.body.getReader()
  const decoder = new TextDecoder("utf-8", { fatal: true })
  let text = "", size = 0
  try {
    for (;;) {
      const part = await reader.read()
      if (part.done) break
      size += part.value.byteLength
      if (size > 262144) throw new Error("Adviser output too large")
      text += decoder.decode(part.value, { stream: true })
    }
    text += decoder.decode()
  } finally {
    await reader.cancel().catch(() => {})
  }
  let content = "", stopped = false, done = false
  for (const line of text.split(/\r?\n/)) {
    if (!line) continue
    if (done || !line.startsWith("data: ")) throw new Error("Invalid adviser frame")
    if (line === "data: [DONE]") { done = true; continue }
    const event = JSON.parse(line.slice(6))
    if (event.error || !Array.isArray(event.choices)) throw new Error("Invalid adviser data")
    if (event.choices.length === 0 && event.usage) continue
    const [choice] = event.choices
    if (stopped || event.choices.length !== 1 || choice.delta.tool_calls || choice.delta.function_call ||
        (choice.finish_reason != null && choice.finish_reason !== "stop")) throw new Error("Invalid advice")
    if (choice.delta.content != null) {
      if (typeof choice.delta.content !== "string") throw new Error("Invalid content")
      content += choice.delta.content
    }
    stopped = choice.finish_reason === "stop"
  }
  if (!done || !stopped || !content) throw new Error("Incomplete advice")
  return { choices: [{ finish_reason: "stop", message: { content } }] }
}
