import { createHash, randomUUID } from "node:crypto"

export const TASK_FIELD = "localRoutingTask"
export const FREE_REPO_AGENT = "free-repo-reader"
export const FREE_REPO_MODEL = "enmaas-muse-spark-open-xhigh"
export const LOCAL_LITELLM_ORIGIN = "http://127.0.0.1:4412"
const readTools = new Set(["read", "grep", "glob"])
const editTools = new Set(["edit", "write", "patch", "apply_patch"])
const testCommand = /^(?:pytest|python(?:3(?:\.\d+)?)? +-m +(pytest|unittest)|go +test|cargo +test|npm +(test|run +test)|pnpm +(test|run +test)|yarn +(test|run +test)|bun +(test|run +test)|uv +run +pytest|vitest|jest|node +--test|swift +test|dotnet +test|mvn +test|(?:\.\/)?gradlew +test)(?=\s|$)/
const blocked = /permission (?:denied|required)|not permitted|not allowed|denied by|request denied|access denied|unauthori[sz]ed|forbidden|\b(?:401|403|404|429)\b|authentication|credential|api key|command not found|no such file|does not exist|not found|outside (?:the )?(?:work|project)|\bcancel(?:led|ed)\b(?![ \t]+0\b)|interrupted|abort(?:ed)?|missing dependenc|module not found|no module named|connection (?:refused|reset)|timed? out|ENOSPC|EACCES|EPERM/i
const testFailure = /(?:\b[1-9]\d* failed\b|\bfail [1-9]\d*\b|^\s*(?:--- )?FAIL(?:ED)?(?:[ :(\[]|$)|\bfailures=[1-9]\d*\b|[1-9]\d* failures\b|\bassert(?:ionerror|ion failed)\b|^\s*not ok \d+)/im
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
const sessionID = /^ses_[A-Za-z0-9]{1,128}$/

export type Outcome = "repeated_tool_failure" | "check_failed_after_repair"
type CheckResult = "passed" | "failed"
type ToolOutcome = {
  sessionID: string
  id: string
  tool: string
  input: unknown
  status: "completed" | "error"
  result?: { output?: unknown; metadata?: unknown; content?: unknown }
  error?: { message?: string }
}
type Task = {
  id: string
  started: number
  repairs: number
  checks: Map<string, number>
  recentFailure?: { fingerprint: string; callID: string }
  outcome?: { type: Outcome; fingerprint: string; id: string }
  acknowledged: boolean
  check?: CheckResult
}
type Message = { role: string; metadata?: Readonly<Record<string, unknown>> }
type RequestMetadata = { session: string; task: string; kind: string; outcome?: Outcome; outcomeID?: string }

function fields(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" ? value as Record<string, unknown> : {}
}

function fingerprint(value: unknown[]) {
  return createHash("sha256").update(JSON.stringify(value, (_, item: unknown) => {
    if (!item || typeof item !== "object" || Array.isArray(item)) return item
    return Object.fromEntries(Object.entries(item).sort(([first], [second]) => first.localeCompare(second)))
  })).digest("hex")
}

function shellResult(event: ToolOutcome) {
  if (event.tool !== "shell" || event.status !== "completed") return
  const input = fields(event.input)
  const command = typeof input.command === "string" ? input.command.trim() : ""
  if (input.background === true || command.length > 1000 || /[\n;&|<>$\x60]/.test(command) || !testCommand.test(command)) return
  const output = fields(event.result?.output)
  const metadata = fields(event.result?.metadata)
  const exit = output.exitCode ?? metadata.exit
  if (metadata.status === "running" || output.signal || output.killed || !Number.isInteger(exit)) return
  const log = typeof output.output === "string" ? output.output : ""
  if (exit !== 0 && (blocked.test(log) || !testFailure.test(log))) return
  return { fingerprint: fingerprint([command, input.workdir ?? null]), passed: exit === 0 }
}

export function createTaskSignals() {
  const tasks = new Map<string, Task>()
  const parents = new Map<string, Task>()

  return {
    activate(session: string, messages: readonly Message[]) {
      if (!sessionID.test(session)) return
      const latest = messages.findLast(message => message.role === "user" && message.metadata?.[TASK_FIELD] !== undefined)
      const id = latest?.metadata?.[TASK_FIELD]
      if (typeof id !== "string" || !uuid.test(id)) {
        tasks.delete(session)
        return
      }
      const task = tasks.get(session)
      if (task?.id === id) return
      if (tasks.size >= 256) {
        const oldest = tasks.keys().next().value
        if (oldest) tasks.delete(oldest)
      }
      tasks.set(session, { id, started: Date.now(), repairs: 0, checks: new Map(), acknowledged: false })
    },

    attachHelper(session: string, parent: string) {
      const task = tasks.get(parent)
      if (!task || !sessionID.test(session)) return
      if (parents.size >= 256) {
        const oldest = parents.keys().next().value
        if (oldest) parents.delete(oldest)
      }
      parents.set(session, task)
    },

    observe(event: ToolOutcome) {
      const task = tasks.get(event.sessionID)
      if (!task) return
      if (event.status === "error") {
        if (!readTools.has(event.tool) || blocked.test(event.error?.message ?? "") || !event.error?.message) {
          task.recentFailure = undefined
          return
        }
        const identity = fingerprint([event.tool, event.input ?? null])
        if (task.recentFailure?.fingerprint === identity && task.recentFailure.callID !== event.id) {
          task.outcome ??= { type: "repeated_tool_failure", fingerprint: identity, id: randomUUID() }
        }
        task.recentFailure = { fingerprint: identity, callID: event.id }
        return
      }
      task.recentFailure = undefined
      if (task.outcome?.type === "repeated_tool_failure" && readTools.has(event.tool) &&
          task.outcome.fingerprint === fingerprint([event.tool, event.input ?? null])) {
        task.outcome = undefined
      }
      if (editTools.has(event.tool)) task.repairs += 1
      const check = shellResult(event)
      if (!check) return
      task.check = check.passed ? "passed" : "failed"
      if (check.passed) {
        task.checks.delete(check.fingerprint)
        if (task.outcome?.type === "check_failed_after_repair" && task.outcome.fingerprint === check.fingerprint) {
          task.outcome = undefined
        }
        return
      }
      const previous = task.checks.get(check.fingerprint)
      if (previous !== undefined && task.repairs > previous) {
        task.outcome ??= { type: "check_failed_after_repair", fingerprint: check.fingerprint, id: randomUUID() }
      }
      if (task.checks.size < 16 || previous !== undefined) task.checks.set(check.fingerprint, task.repairs)
    },

    request(input: { sessionID: string; kind: string; model: string; url: string }): RequestMetadata | undefined {
      const url = new URL(input.url)
      if (url.origin !== LOCAL_LITELLM_ORIGIN || !url.pathname.startsWith("/v1/") || !sessionID.test(input.sessionID)) return
      const helper = input.model === FREE_REPO_MODEL
      const task = helper ? parents.get(input.sessionID) ?? tasks.get(input.sessionID) : tasks.get(input.sessionID)
      if (!task || (!helper && !["work", "auto"].includes(input.model))) return
      const result: RequestMetadata = {
        session: input.sessionID,
        task: task.id,
        kind: helper && input.kind === "primary" ? "helper" : input.kind,
      }
      if (!helper && input.kind === "primary" && task.outcome && !task.acknowledged) {
        result.outcome = task.outcome.type
        result.outcomeID = task.outcome.id
      }
      return result
    },

    acknowledge(request: Request, response: Response) {
      if (new URL(request.url).origin !== LOCAL_LITELLM_ORIGIN || response.redirected ||
          (response.url && new URL(response.url).origin !== LOCAL_LITELLM_ORIGIN) ||
          request.headers.get("x-local-kind") !== "primary") return
      const id = request.headers.get("x-local-outcome-id")
      if (!id || response.headers.get("x-local-outcome-ack") !== id) return
      const task = tasks.get(request.headers.get("x-local-session") ?? "")
      if (task?.id === request.headers.get("x-local-task") && task?.outcome?.id === id) {
        task.acknowledged = true
      }
    },

    finished(session: string, execution: "succeeded" | "failed" | "interrupted") {
      const task = tasks.get(session)
      if (!task) return
      tasks.delete(session)
      return {
        task: task.id,
        execution,
        observed_check: task.check ?? "not_observed",
        elapsed_ms: Math.max(0, Date.now() - task.started),
      }
    },

    remove(session: string) {
      tasks.delete(session)
      parents.delete(session)
    },
  }
}
