import { createHash } from "node:crypto"

export const DEFAULT_ORCHESTRATOR_AGENTS = Object.freeze(["stack-orchestrator"])

export type OrchestratorTurnGuardOptions = {
  /** Agent names treated as the ordinary orchestrator. Defaults to stack-orchestrator. */
  agents?: readonly string[]
  maxSessions?: number
  maxAssignmentsPerTurn?: number
}

export type OrchestratorContextEvent = {
  sessionID?: unknown
  agent?: unknown
  messages?: unknown
}

export type OrchestratorToolEvent = {
  sessionID?: unknown
  agent?: unknown
  tool?: unknown
  id?: unknown
  input?: unknown
  status?: unknown
  error?: unknown
  result?: unknown
}

type ToolCall = { input: Record<string, unknown>; callID?: string }
type TurnState = {
  turn: string
  seen: Set<string>
  denied: boolean
  deniedCalls: Set<string>
}
type SessionState = { turn: TurnState }
type ChildLink = { parentSession: string; turn: string }
type WorkerDenial = { parentSession?: string; turn?: string; calls: Set<string> }

const READ_ONLY_TOOLS = new Set(["read", "grep", "glob", "list", "question"])

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value)
}

function firstString(...values: unknown[]): string | undefined {
  for (const value of values) {
    if (typeof value === "string" && value.trim().length > 0) return value
  }
  return undefined
}

function canonical(value: unknown, seen = new Set<object>()): string {
  if (value === null) return "null"
  const kind = typeof value
  if (kind === "string" || kind === "boolean") return JSON.stringify(value)
  if (kind === "number") return Number.isFinite(value as number) ? String(value) : "null"
  if (kind === "bigint") return JSON.stringify(String(value))
  if (kind === "undefined" || kind === "function" || kind === "symbol") return "null"
  if (Array.isArray(value)) {
    if (seen.has(value)) return "null"
    seen.add(value)
    const result = `[${value.map((entry) => canonical(entry, seen)).join(",")}]`
    seen.delete(value)
    return result
  }
  if (kind === "object") {
    const object = value as Record<string, unknown>
    if (seen.has(object)) return "null"
    seen.add(object)
    const parts = Object.keys(object).sort().flatMap((key) => {
      const entry = object[key]
      if (entry === undefined || typeof entry === "function" || typeof entry === "symbol") return []
      return [`${JSON.stringify(key)}:${canonical(entry, seen)}`]
    })
    seen.delete(object)
    return `{${parts.join(",")}}`
  }
  return "null"
}

function fingerprint(label: string, value: unknown): string {
  return createHash("sha256").update(label).update("\u0000").update(canonical(value)).digest("hex")
}

function messageText(content: unknown): string {
  if (typeof content === "string") return content
  if (!Array.isArray(content)) return ""
  return content.flatMap((part) => {
    if (!isRecord(part)) return []
    if (part.type === "text" && typeof part.text === "string") return [part.text]
    if (part.type === undefined && typeof part.text === "string") return [part.text]
    return []
  }).join("\n")
}

function isInjectedUserMessage(message: Record<string, unknown>): boolean {
  const metadata = isRecord(message.metadata) ? message.metadata : undefined
  if (metadata?.source === "subagent" || typeof metadata?.childID === "string") return true
  return /^\s*<background-result\b/.test(messageText(message.content))
}

function latestUserTurn(messages: readonly unknown[]): { index: number; key: string } | undefined {
  let index = -1
  let count = 0
  for (let position = 0; position < messages.length; position++) {
    const message = messages[position]
    if (!isRecord(message) || message.role !== "user" || isInjectedUserMessage(message)) continue
    index = position
    count += 1
  }
  if (index < 0) return undefined
  const message = messages[index] as Record<string, unknown>
  const metadata = isRecord(message.metadata) ? message.metadata : undefined
  const id = firstString(message.messageID, message.id, metadata?.messageID, metadata?.messageId)
  const key = id
    ? fingerprint("user-turn-id", id)
    : fingerprint("user-turn-content", [messageText(message.content), count])
  return { index, key }
}

function parseInput(value: unknown): Record<string, unknown> | undefined {
  if (isRecord(value)) return value
  if (typeof value !== "string") return undefined
  try {
    const parsed: unknown = JSON.parse(value)
    return isRecord(parsed) ? parsed : undefined
  } catch {
    return undefined
  }
}

function addToolCall(calls: ToolCall[], name: unknown, args: unknown, callID: unknown): void {
  if (name !== "subagent") return
  const input = parseInput(args)
  if (!input) return
  const id = firstString(callID)
  calls.push(id ? { input, callID: id } : { input })
}

function addToolLikeCall(calls: ToolCall[], entry: Record<string, unknown>): void {
  const fn = isRecord(entry.function) ? entry.function : undefined
  const state = isRecord(entry.state) ? entry.state : undefined
  const invocation = isRecord(entry.toolInvocation) ? entry.toolInvocation : undefined
  const name = firstString(
    entry.toolName, entry.tool, entry.name, fn?.name, invocation?.toolName, state?.tool,
  )
  const args = entry.input ?? entry.args ?? entry.arguments ?? fn?.arguments
    ?? state?.input ?? state?.args ?? invocation?.args
  const callID = firstString(
    entry.callID, entry.callId, entry.toolCallId, entry.tool_call_id, entry.id,
    state?.callID, state?.callId, state?.id, invocation?.toolCallId,
  )
  addToolCall(calls, name, args, callID)
}

function collectSubagentCalls(messages: readonly unknown[], startIndex: number): ToolCall[] {
  const calls: ToolCall[] = []
  for (let position = startIndex; position < messages.length; position++) {
    const message = messages[position]
    if (!isRecord(message)) continue
    const metadata = isRecord(message.metadata) ? message.metadata : undefined
    for (const collection of [
      message.toolCalls, message.tool_calls, message.toolInvocations, message.tool_invocations,
      metadata?.toolCalls, metadata?.tool_calls,
    ]) {
      if (!Array.isArray(collection)) continue
      for (const entry of collection) if (isRecord(entry)) addToolLikeCall(calls, entry)
    }
    if (Array.isArray(message.content)) {
      for (const part of message.content) {
        if (!isRecord(part)) continue
        const type = typeof part.type === "string" ? part.type : ""
        if (/^(?:tool|tool[-_]call|tool[-_]invocation|function[-_]call)$/i.test(type)
            || isRecord(part.toolInvocation)) {
          addToolLikeCall(calls, part)
        }
      }
    }
    if (typeof message.tool === "string" || typeof message.toolName === "string") {
      addToolLikeCall(calls, message)
    }
  }
  return calls
}

function resultChildSession(result: unknown): string | undefined {
  if (!isRecord(result)) return undefined
  const metadata = isRecord(result.metadata) ? result.metadata : undefined
  return firstString(metadata?.sessionID, metadata?.sessionId, result.sessionID, result.childID)
}

function isPermissionDenial(event: OrchestratorToolEvent): boolean {
  if (event.status === "denied" || event.status === "permission_denied") return true
  const candidates: unknown[] = [event.error]
  if (isRecord(event.error)) {
    candidates.push(event.error.error, event.error.cause)
  }
  if (isRecord(event.result)) candidates.push(event.result.error)
  for (const candidate of candidates) {
    if (!isRecord(candidate)) continue
    const tags = [
      candidate._tag, candidate.name, candidate.code, candidate.type,
      isRecord(candidate.data) ? candidate.data._tag : undefined,
    ]
    for (const tag of tags) {
      if (typeof tag !== "string") continue
      if (tag === "Permission.BlockedError"
          || /^Permission\.(?:Blocked|Denied)/i.test(tag)
          || /^PermissionDenied(?:Error)?$/i.test(tag)) return true
    }
  }
  return false
}

function trimMap(map: Map<string, unknown>, limit: number): void {
  while (map.size > limit) {
    const oldest = map.keys().next().value
    if (oldest === undefined) break
    map.delete(oldest)
  }
}

function rememberInSet(set: Set<string>, value: string, limit: number): void {
  set.delete(value)
  set.add(value)
  while (set.size > limit) {
    const oldest = set.values().next().value
    if (oldest === undefined) break
    set.delete(oldest)
  }
}

export function createOrchestratorTurnGuard(options: OrchestratorTurnGuardOptions = {}) {
  const agents = new Set(options.agents ?? DEFAULT_ORCHESTRATOR_AGENTS)
  const maxSessions = Math.max(1, Math.min(options.maxSessions ?? 512, 4096))
  const maxAssignments = Math.max(1, Math.min(options.maxAssignmentsPerTurn ?? 512, 4096))
  const sessions = new Map<string, SessionState>()
  const childParents = new Map<string, ChildLink>()
  const workerDenials = new Map<string, WorkerDenial>()

  const eligible = (agent: unknown) => typeof agent === "string" && agents.has(agent)

  const blankTurn = (turn: string): TurnState => ({
    turn, seen: new Set<string>(), denied: false, deniedCalls: new Set<string>(),
  })

  const stateFor = (sessionID: string): SessionState => {
    let state = sessions.get(sessionID)
    if (state) {
      sessions.delete(sessionID)
      sessions.set(sessionID, state)
      return state
    }
    state = { turn: blankTurn("") }
    sessions.set(sessionID, state)
    trimMap(sessions, maxSessions)
    return state
  }

  const childDenialActive = (childSession: string): boolean => {
    if (!childParents.has(childSession)) return false
    const denial = workerDenials.get(childSession)
    if (!denial) return false
    if (denial.parentSession && denial.turn) {
      const parent = sessions.get(denial.parentSession)
      if (parent && parent.turn.turn && parent.turn.turn !== denial.turn) {
        workerDenials.delete(childSession)
        return false
      }
    }
    return true
  }

  const linkChild = (childSession: string, parentSession: string, turn: TurnState): void => {
    childParents.delete(childSession)
    childParents.set(childSession, { parentSession, turn: turn.turn })
    trimMap(childParents, maxSessions * 4)
    const denial = workerDenials.get(childSession)
    if (!denial) return
    denial.parentSession = parentSession
    denial.turn = turn.turn
    if (childDenialActive(childSession)) turn.denied = true
  }

  const recordDenial = (
    sessionID: string, tool: string, input: unknown, orchestrator: boolean,
  ): void => {
    const call = fingerprint("tool-call", { tool, input })
    const state = sessions.get(sessionID)
    if (orchestrator || state) {
      const turn = stateFor(sessionID).turn
      turn.denied = true
      rememberInSet(turn.deniedCalls, call, maxAssignments)
      return
    }
    let denial = workerDenials.get(sessionID)
    if (!denial) {
      denial = { calls: new Set<string>() }
      workerDenials.set(sessionID, denial)
      trimMap(workerDenials, maxSessions * 4)
    } else {
      workerDenials.delete(sessionID)
      workerDenials.set(sessionID, denial)
    }
    rememberInSet(denial.calls, call, maxAssignments)
    const link = childParents.get(sessionID)
    if (!link) return
    denial.parentSession = link.parentSession
    denial.turn = link.turn
    if (!childDenialActive(sessionID)) return
    const parent = sessions.get(link.parentSession)
    if (parent && parent.turn.turn === link.turn) parent.turn.denied = true
  }

  return {
    /** Reconcile the current native user turn and any subagent calls after resume. */
    context(event: OrchestratorContextEvent): void {
      if (!eligible(event.agent)) return
      const sessionID = firstString(event.sessionID)
      if (!sessionID) return
      const messages = Array.isArray(event.messages) ? event.messages : []
      const latest = latestUserTurn(messages)
      const session = stateFor(sessionID)
      if (latest) {
        if (session.turn.turn && session.turn.turn !== latest.key) {
          session.turn = blankTurn(latest.key)
        } else if (!session.turn.turn) {
          session.turn.turn = latest.key
        }
      }
      const turn = session.turn
      const startIndex = latest ? latest.index + 1 : 0
      for (const call of collectSubagentCalls(messages, startIndex)) {
        rememberInSet(turn.seen, fingerprint("subagent-input", call.input), maxAssignments)
      }
      for (let position = startIndex; position < messages.length; position++) {
        const message = messages[position]
        if (!isRecord(message)) continue
        const metadata = isRecord(message.metadata) ? message.metadata : undefined
        const childID = firstString(metadata?.childID)
        if (childID) linkChild(childID, sessionID, turn)
      }
    },

    /** Call from tool execute.before. Throws when a duplicate/fallback is blocked. */
    beforeTool(event: OrchestratorToolEvent): void {
      const sessionID = firstString(event.sessionID)
      if (!sessionID) return
      const tool = typeof event.tool === "string" ? event.tool : ""
      if (!eligible(event.agent)) {
        if (childDenialActive(sessionID)) {
          const denial = workerDenials.get(sessionID)!
          const call = fingerprint("tool-call", { tool, input: event.input })
          if (!READ_ONLY_TOOLS.has(tool) || denial.calls.has(call)) {
            throw new Error("Permission denial recorded in this user turn; retry or fallback is blocked")
          }
        }
        return
      }
      const turn = stateFor(sessionID).turn
      if (turn.denied) {
        const call = fingerprint("tool-call", { tool, input: event.input })
        if (!READ_ONLY_TOOLS.has(tool) || turn.deniedCalls.has(call)) {
          throw new Error("Permission denial recorded in this user turn; retry or fallback is blocked")
        }
      }
      if (tool !== "subagent" || !isRecord(event.input)) return
      const assignment = fingerprint("subagent-input", event.input)
      if (turn.seen.has(assignment)) {
        throw new Error("Duplicate identical worker assignment blocked in this user turn")
      }
      rememberInSet(turn.seen, assignment, maxAssignments)
    },

    /** Call from tool execute.after. Tracks denials and child sessions without storing prompts. */
    afterTool(event: OrchestratorToolEvent): void {
      const sessionID = firstString(event.sessionID)
      if (!sessionID) return
      const tool = typeof event.tool === "string" ? event.tool : ""
      if (isPermissionDenial(event)) {
        recordDenial(sessionID, tool, event.input, eligible(event.agent))
      }
      if (tool !== "subagent" || !eligible(event.agent)) return
      const childID = resultChildSession(event.result)
      if (!childID || childID === sessionID) return
      const turn = stateFor(sessionID).turn
      linkChild(childID, sessionID, turn)
      const denial = workerDenials.get(childID)
      if (denial) {
        denial.parentSession = sessionID
        denial.turn = turn.turn
        if (childDenialActive(childID)) turn.denied = true
      }
    },

    /** Forget one deleted session, or all state when called without an id. */
    cleanup(sessionID?: string): void {
      if (sessionID === undefined) {
        sessions.clear()
        childParents.clear()
        workerDenials.clear()
        return
      }
      sessions.delete(sessionID)
      workerDenials.delete(sessionID)
      childParents.delete(sessionID)
      for (const [child, link] of childParents) {
        if (link.parentSession !== sessionID) continue
        childParents.delete(child)
        const denial = workerDenials.get(child)
        if (denial?.parentSession === sessionID) workerDenials.delete(child)
      }
      for (const [worker, denial] of workerDenials) {
        if (denial.parentSession === sessionID) workerDenials.delete(worker)
      }
    },
  }
}

export type OrchestratorTurnGuard = ReturnType<typeof createOrchestratorTurnGuard>
