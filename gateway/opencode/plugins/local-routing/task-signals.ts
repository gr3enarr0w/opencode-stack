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

export type TrustedAssignmentInput = Readonly<{
  taskID: string
  ownerSession: string
  parentAssignment?: string | null
  scopeRevision: string
  dependencies?: readonly string[]
  criteria: readonly string[]
}>
export type TrustedAssignment = Readonly<{
  taskID: string
  ownerSession: string
  parentAssignment: string | null
  scopeRevision: string
  dependencies: readonly string[]
  criteria: readonly string[]
  state: "active" | "completed"
}>
export type CompleteAssignmentInput = Readonly<{
  taskID: string
  ownerSession: string
  scopeRevision: string
  criteria?: readonly string[]
}>
export type TrustedExecution = Readonly<{ sessionID: string; taskID: string; startedAt: number }>
export type ExecutionStart = TrustedExecution | { taskID: string; startedAt?: never; rejected: string }
export type FinishedResult = Readonly<{
  task: string
  execution: "succeeded" | "failed" | "interrupted"
  observed_check?: "passed" | "failed" | "not_observed"
  elapsed_ms?: number
  rejected?: string
}>
type ExecutionEnvelope = Readonly<{ id: string; created: number }>

function validEnvelope(event: ExecutionEnvelope | undefined): event is ExecutionEnvelope {
  return typeof event?.id === "string" && event.id.length > 0 && event.id.length <= 256 &&
    Number.isSafeInteger(event.created) && event.created >= 0
}
export type TrustedAssignmentsOptions = Readonly<{
  approvedScopeRevisions?: readonly string[]
  scopeRevision?: string
  criteria?: readonly string[]
  dependencies?: readonly string[]
}>
export type TaskSignalsOptions = Readonly<{
  trustedAssignments?: boolean | TrustedAssignmentsOptions
  approvedScopeRevisions?: readonly string[]
  scopeRevision?: string
  criteria?: readonly string[]
  dependencies?: readonly string[]
  trustedScopeRevision?: string
  trustedCriteria?: readonly string[]
  trustedDependencies?: readonly string[]
}>
export type DispatchAssignmentInput = Readonly<{
  ownerSession: string
  messageID?: string
  parentAssignment?: string | null
  taskID?: string
}>
export type DispatchAssignmentResult = Readonly<{
  taskID?: string
  assignment?: TrustedAssignment
  duplicate?: boolean
  rejected?: string
}>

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

export function createTaskSignals(options: TaskSignalsOptions = {}) {
  type Assignment = {
    taskID: string
    ownerSession: string
    parentAssignment: string | null
    scopeRevision: string
    dependencies: string[]
    criteria: string[]
    state: "active" | "completed"
    started: number
    completedAt?: number
  }

  const MAX_APPROVALS = 256
  const MAX_ASSIGNMENTS = 256
  const MAX_DISPATCHES = 256

  const tasks = new Map<string, Task>()
  const parents = new Map<string, Task>()
  const trusted = options.trustedAssignments !== undefined && options.trustedAssignments !== false
  const approvedRevisions = new Set<string>()
  const assignments = new Map<string, Assignment>()
  const activeAssignments = new Map<string, string>()
  const executions = new Map<string, {
    ownerSession: string; scopeRevision: string; taskID: string; startedAt: number; ambiguous?: boolean
  }>()
  const executionEvents = new Set<string>()
  const executionWatermarks = new Map<string, number>()
  const dispatches = new Map<string, { ownerSession: string; taskID: string }>()
  const trustedSessions = new Set<string>()

  function validRevision(value: unknown): value is string {
    return typeof value === "string" && value.length > 0 && value.length <= 256
  }

  function validIDs(value: unknown): string[] | undefined {
    if (!Array.isArray(value) || value.length > 256) return
    const out: string[] = []
    const seen = new Set<string>()
    for (const item of value) {
      if (typeof item !== "string" || item.length === 0 || item.length > 256 || seen.has(item)) return
      seen.add(item)
      out.push(item)
    }
    return out
  }

  function addApproved(revision: string) {
    if (approvedRevisions.has(revision)) return
    if (approvedRevisions.size >= MAX_APPROVALS) {
      const oldest = approvedRevisions.values().next().value
      if (oldest !== undefined) approvedRevisions.delete(oldest)
    }
    approvedRevisions.add(revision)
  }

  const nestedOption: unknown = options.trustedAssignments
  const nested: TrustedAssignmentsOptions | undefined = trusted && typeof nestedOption === "object" && nestedOption !== null
    ? nestedOption as TrustedAssignmentsOptions : undefined
  const scopeRevisionOption = nested?.scopeRevision !== undefined ? nested.scopeRevision
    : options.scopeRevision !== undefined ? options.scopeRevision : options.trustedScopeRevision
  const defaultScopeRevision = validRevision(scopeRevisionOption) ? scopeRevisionOption : undefined
  const criteriaOption = nested?.criteria !== undefined ? nested.criteria
    : options.criteria !== undefined ? options.criteria : options.trustedCriteria
  const defaultCriteria = criteriaOption === undefined ? [] : validIDs(criteriaOption)
  const dependenciesOption = nested?.dependencies !== undefined ? nested.dependencies
    : options.dependencies !== undefined ? options.dependencies : options.trustedDependencies
  const defaultDependencies = dependenciesOption === undefined ? [] : validIDs(dependenciesOption)
  const approvedOption = nested?.approvedScopeRevisions !== undefined
    ? nested.approvedScopeRevisions : options.approvedScopeRevisions

  if (trusted) {
    if (approvedOption === undefined) {
      if (defaultScopeRevision) addApproved(defaultScopeRevision)
    } else if (Array.isArray(approvedOption)) {
      for (const revision of approvedOption) {
        if (validRevision(revision)) addApproved(revision)
      }
    }
  }

  function normalize(input: TrustedAssignmentInput) {
    if (!uuid.test(input.taskID) || !sessionID.test(input.ownerSession) || !validRevision(input.scopeRevision)) return
    const parent = input.parentAssignment === undefined || input.parentAssignment === null ? null : input.parentAssignment
    if (parent !== null && !uuid.test(parent)) return
    const rawDependencies = input.dependencies === undefined ? [] : input.dependencies
    if (!Array.isArray(rawDependencies) || rawDependencies.length > 256) return
    const dependencies: string[] = []
    const seenDependencies = new Set<string>()
    for (const dependency of rawDependencies) {
      if (typeof dependency !== "string" || !uuid.test(dependency) || dependency === input.taskID || seenDependencies.has(dependency)) return
      seenDependencies.add(dependency)
      dependencies.push(dependency)
    }
    const criteria = validIDs(input.criteria)
    if (!criteria) return
    return {
      taskID: input.taskID,
      ownerSession: input.ownerSession,
      parentAssignment: parent,
      scopeRevision: input.scopeRevision,
      dependencies,
      criteria,
    }
  }

  function sameSet(left: readonly string[], right: readonly string[]) {
    if (left.length !== right.length) return false
    const values = new Set(left)
    return right.every(value => values.has(value))
  }

  function dependenciesMet(dependencies: readonly string[]) {
    return dependencies.every(dependency => assignments.get(dependency)?.state === "completed")
  }

  function snapshot(assignment: Assignment): TrustedAssignment {
    return {
      taskID: assignment.taskID,
      ownerSession: assignment.ownerSession,
      parentAssignment: assignment.parentAssignment,
      scopeRevision: assignment.scopeRevision,
      dependencies: [...assignment.dependencies],
      criteria: [...assignment.criteria],
      state: assignment.state,
    }
  }

  function ensureTask(assignment: Assignment, reset: boolean) {
    const existing = tasks.get(assignment.ownerSession)
    if (!reset && existing?.id === assignment.taskID) return existing
    if (!existing && tasks.size >= 256) {
      const oldest = [...tasks.keys()].find(session => !activeAssignments.has(session))
      if (oldest) tasks.delete(oldest)
    }
    const task: Task = {
      id: assignment.taskID,
      started: assignment.started,
      repairs: 0,
      checks: new Map(),
      acknowledged: false,
    }
    tasks.set(assignment.ownerSession, task)
    return task
  }

  function referencedByActive(taskID: string) {
    for (const assignment of assignments.values()) {
      if (assignment.state !== "active" || assignment.taskID === taskID) continue
      if (assignment.parentAssignment === taskID || assignment.dependencies.includes(taskID)) return true
    }
    return false
  }

  function evictCompletedAssignment(protectedIDs: ReadonlySet<string>) {
    let candidate: Assignment | undefined
    for (const assignment of assignments.values()) {
      if (assignment.state !== "completed" || protectedIDs.has(assignment.taskID) || referencedByActive(assignment.taskID)) continue
      if (!candidate || (assignment.completedAt ?? 0) < (candidate.completedAt ?? 0)) candidate = assignment
    }
    if (!candidate) return false
    assignments.delete(candidate.taskID)
    return true
  }

  function bind(input: TrustedAssignmentInput): { assignment?: TrustedAssignment; rejected?: string } {
    if (!trusted) return { rejected: "invalid_assignment" }
    const normalized = normalize(input)
    if (!normalized) return { rejected: "invalid_assignment" }
    if (!approvedRevisions.has(normalized.scopeRevision)) return { rejected: "scope_changed" }
    if (assignments.has(normalized.taskID)) return { rejected: "duplicate_task" }
    if (activeAssignments.has(normalized.ownerSession)) return { rejected: "owner_changed" }
    if (normalized.parentAssignment !== null) {
      const parent = assignments.get(normalized.parentAssignment)
      if (!parent || parent.state !== "active" || parent.ownerSession === normalized.ownerSession) {
        return { rejected: "parent_unavailable" }
      }
    }
    if (!dependenciesMet(normalized.dependencies)) return { rejected: "dependencies_unmet" }
    if (assignments.size >= MAX_ASSIGNMENTS) {
      const protectedIDs = new Set<string>(normalized.dependencies)
      if (normalized.parentAssignment !== null) protectedIDs.add(normalized.parentAssignment)
      if (!evictCompletedAssignment(protectedIDs)) return { rejected: "assignment_limit" }
    }
    const assignment: Assignment = {
      ...normalized,
      state: "active",
      started: Date.now(),
    }
    assignments.set(assignment.taskID, assignment)
    activeAssignments.set(assignment.ownerSession, assignment.taskID)
    trustedSessions.add(assignment.ownerSession)
    ensureTask(assignment, true)
    return { assignment: snapshot(assignment) }
  }

  function rememberDispatch(key: string, ownerSession: string, taskID: string) {
    if (dispatches.has(key)) return
    if (dispatches.size >= MAX_DISPATCHES) {
      const oldest = dispatches.keys().next().value
      if (oldest !== undefined) dispatches.delete(oldest)
    }
    dispatches.set(key, { ownerSession, taskID })
  }

  function ownedAssignment(session: string) {
    const taskID = activeAssignments.get(session)
    const assignment = taskID ? assignments.get(taskID) : undefined
    if (assignment?.state === "active" && assignment.ownerSession === session) return assignment
  }

  function activeAssignment(session: string) {
    const assignment = ownedAssignment(session)
    if (!assignment || !approvedRevisions.has(assignment.scopeRevision) || !dependenciesMet(assignment.dependencies)) return
    if (assignment.parentAssignment !== null && !assignments.has(assignment.parentAssignment)) return
    return assignment
  }

  function readExecutionContext(session: string): TrustedExecution | undefined {
    const record = executions.get(session)
    if (record?.ownerSession !== session || record.ambiguous || activeAssignment(session)?.taskID !== record.taskID) return
    return { sessionID: session, taskID: record.taskID, startedAt: record.startedAt }
  }

  function rememberExecutionEvent(id: string) {
    if (executionEvents.has(id)) return false
    if (executionEvents.size >= 1024) {
      const oldest = executionEvents.values().next().value
      if (oldest !== undefined) executionEvents.delete(oldest)
    }
    executionEvents.add(id)
    return true
  }

  function advanceWatermark(session: string, created: number) {
    if (created <= (executionWatermarks.get(session) ?? -1)) return
    executionWatermarks.delete(session)
    if (executionWatermarks.size >= 256) {
      const oldest = executionWatermarks.keys().next().value
      if (oldest !== undefined) executionWatermarks.delete(oldest)
    }
    executionWatermarks.set(session, created)
  }

  return {
    activate(session: string, messages: readonly Message[]) {
      if (!sessionID.test(session) || trusted) return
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

    approveScopeRevision(revision: string) {
      if (!trusted || !validRevision(revision)) return false
      addApproved(revision)
      return true
    },

    revokeScopeRevision(revision: string) {
      if (!trusted || !validRevision(revision)) return false
      return approvedRevisions.delete(revision)
    },

    dispatchAssignment(input: DispatchAssignmentInput): DispatchAssignmentResult {
      if (!trusted || !sessionID.test(input.ownerSession)) return { rejected: "invalid_assignment" }
      const ownerSession = input.ownerSession
      const messageID = typeof input.messageID === "string" && input.messageID.length > 0 && input.messageID.length <= 256
        ? input.messageID : undefined
      const dispatchKey = messageID
      if (dispatchKey !== undefined) {
        const remembered = dispatches.get(dispatchKey)
        if (remembered) {
          if (remembered.ownerSession !== ownerSession) return { rejected: "owner_changed" }
          const assignment = assignments.get(remembered.taskID)
          if (assignment) {
            if (assignment.ownerSession !== ownerSession) return { rejected: "owner_changed" }
            return { taskID: assignment.taskID, assignment: snapshot(assignment), duplicate: true }
          }
          dispatches.delete(dispatchKey)
        }
      }
      const activeID = activeAssignments.get(ownerSession)
      if (activeID !== undefined) {
        const active = assignments.get(activeID)
        if (active && active.state === "active" && active.ownerSession === ownerSession) {
          if (dispatchKey !== undefined) rememberDispatch(dispatchKey, ownerSession, active.taskID)
          return { taskID: active.taskID, assignment: snapshot(active), duplicate: true }
        }
        return { rejected: "owner_changed" }
      }
      if (!defaultScopeRevision) return { rejected: "missing_scope_revision" }
      if (defaultCriteria === undefined || defaultDependencies === undefined) return { rejected: "invalid_assignment" }
      const taskID = input.taskID === undefined ? randomUUID() : input.taskID
      const parentAssignment = input.parentAssignment === undefined || input.parentAssignment === null ? null : input.parentAssignment
      const result = bind({
        taskID,
        ownerSession,
        parentAssignment,
        scopeRevision: defaultScopeRevision,
        dependencies: [...defaultDependencies],
        criteria: [...defaultCriteria],
      })
      if (!result.assignment) return { rejected: result.rejected ?? "invalid_assignment" }
      if (dispatchKey !== undefined) rememberDispatch(dispatchKey, ownerSession, result.assignment.taskID)
      return { taskID: result.assignment.taskID, assignment: result.assignment }
    },

    assignmentFor(session: string): TrustedAssignment | undefined {
      const assignment = ownedAssignment(session)
      if (assignment) return snapshot(assignment)
    },

    bindAssignment(input: TrustedAssignmentInput): TrustedAssignment | undefined {
      if (!trusted) return
      return bind(input).assignment
    },

    continueAssignment(input: TrustedAssignmentInput): TrustedAssignment | undefined {
      if (!trusted) return
      const normalized = normalize(input)
      if (!normalized) return
      const assignment = assignments.get(normalized.taskID)
      if (!assignment || assignment.state !== "active") return
      if (assignment.ownerSession !== normalized.ownerSession) return
      if (assignment.parentAssignment !== normalized.parentAssignment) return
      if (assignment.scopeRevision !== normalized.scopeRevision || !approvedRevisions.has(assignment.scopeRevision)) return
      if (!sameSet(assignment.dependencies, normalized.dependencies) || !sameSet(assignment.criteria, normalized.criteria)) return
      if (activeAssignments.get(assignment.ownerSession) !== assignment.taskID) return
      if (!dependenciesMet(assignment.dependencies)) return
      if (assignment.parentAssignment !== null && !assignments.has(assignment.parentAssignment)) return
      ensureTask(assignment, false)
      return snapshot(assignment)
    },

    completeAssignment(input: CompleteAssignmentInput): TrustedAssignment | undefined {
      if (!trusted) return
      if (!uuid.test(input.taskID) || !sessionID.test(input.ownerSession) || !validRevision(input.scopeRevision)) return
      const assignment = assignments.get(input.taskID)
      if (!assignment || assignment.state !== "active") return
      if (assignment.ownerSession !== input.ownerSession) return
      if (assignment.scopeRevision !== input.scopeRevision || !approvedRevisions.has(assignment.scopeRevision)) return
      if (activeAssignments.get(assignment.ownerSession) !== assignment.taskID) return
      if (!dependenciesMet(assignment.dependencies)) return
      if (assignment.parentAssignment !== null && !assignments.has(assignment.parentAssignment)) return
      if (input.criteria !== undefined) {
        const claimed = validIDs(input.criteria)
        if (!claimed) return
        const bound = new Set(assignment.criteria)
        if (!claimed.every(criterion => bound.has(criterion))) return
      }
      assignment.state = "completed"
      assignment.completedAt = Date.now()
      activeAssignments.delete(assignment.ownerSession)
      if (executions.get(assignment.ownerSession)?.taskID === assignment.taskID) executions.delete(assignment.ownerSession)
      if (tasks.get(assignment.ownerSession)?.id === assignment.taskID) tasks.delete(assignment.ownerSession)
      trustedSessions.delete(assignment.ownerSession)
      return snapshot(assignment)
    },

    startExecution(session: string, event?: ExecutionEnvelope): ExecutionStart | undefined {
      if (!trusted || !sessionID.test(session)) return
      const assignment = ownedAssignment(session)?.taskID
      const record = executions.get(session)
      const rejected = (reason: string) => assignment ? { taskID: assignment, rejected: reason } : undefined
      if (record && (record.ownerSession !== session || record.taskID !== assignment)) return rejected("owner_changed")
      if (!validEnvelope(event)) {
        if (record) record.ambiguous = true
        return rejected("invalid_envelope")
      }
      if (!rememberExecutionEvent(event.id)) return rejected("duplicate_event")
      if (record?.ambiguous) return rejected("ambiguous_execution")
      const watermark = executionWatermarks.get(session) ?? -1
      if (record) {
        if (event.created <= watermark) {
          if (event.created === watermark) record.ambiguous = true
          return rejected(event.created === watermark ? "ambiguous_execution" : "stale_execution")
        }
        // Without a run ID an unseen newer start cannot be distinguished from a legitimate restart.
        record.ambiguous = true
        return rejected("ambiguous_execution")
      }
      if (event.created <= watermark) return rejected(event.created === watermark ? "ambiguous_execution" : "stale_execution")
      const active = activeAssignment(session)
      if (!active) return
      executions.set(session, {
        ownerSession: session, scopeRevision: active.scopeRevision, taskID: active.taskID, startedAt: event.created,
      })
      advanceWatermark(session, event.created)
      return { sessionID: session, taskID: active.taskID, startedAt: event.created }
    },

    executionContext(session: string): TrustedExecution | undefined {
      return readExecutionContext(session)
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
      if (trusted && trustedSessions.has(event.sessionID) && !readExecutionContext(event.sessionID)) return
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
      if (!helper && !["work", "auto"].includes(input.model)) return
      if (trusted && trustedSessions.has(input.sessionID) && !readExecutionContext(input.sessionID)) return
      const task = helper ? parents.get(input.sessionID) ?? tasks.get(input.sessionID) : tasks.get(input.sessionID)
      if (!task) return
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

    finished(session: string, execution: "succeeded" | "failed" | "interrupted", event?: ExecutionEnvelope): FinishedResult | undefined {
      if (trusted) {
        const record = executions.get(session)
        if (!record) return
        const rejected = (reason: string): FinishedResult => ({ task: record.taskID, execution, rejected: reason })
        if (record.ownerSession !== session) return rejected("owner_changed")
        if (!validEnvelope(event)) return rejected("invalid_envelope")
        if (!rememberExecutionEvent(event.id)) return rejected("duplicate_event")
        if (record.ambiguous) return rejected("ambiguous_execution")
        const watermark = executionWatermarks.get(session) ?? record.startedAt
        if (event.created <= record.startedAt) {
          return rejected(event.created === record.startedAt ? "ambiguous_execution" : "stale_execution")
        }
        if (event.created <= watermark) {
          return rejected(event.created === watermark ? "ambiguous_execution" : "stale_execution")
        }
        advanceWatermark(session, event.created)
        executions.delete(session)
        const assignment = assignments.get(record.taskID)
        if (!assignment) return rejected("stale_execution")
        if (assignment.ownerSession !== session) return rejected("owner_changed")
        if (assignment.state !== "active") return rejected("stale_execution")
        if (activeAssignments.get(session) !== assignment.taskID) return rejected("owner_changed")
        if (record.scopeRevision !== assignment.scopeRevision || !approvedRevisions.has(assignment.scopeRevision)) {
          return rejected("scope_changed")
        }
        if (!dependenciesMet(assignment.dependencies)) return rejected("dependency_changed")
        if (assignment.parentAssignment !== null && !assignments.has(assignment.parentAssignment)) {
          return rejected("dependency_changed")
        }
        const task = tasks.get(session)
        const summary: FinishedResult = {
          task: assignment.taskID,
          execution,
          observed_check: task?.check ?? "not_observed",
          elapsed_ms: Math.max(0, Date.now() - record.startedAt),
        }
        if (execution === "succeeded") {
          assignment.state = "completed"
          assignment.completedAt = Date.now()
          activeAssignments.delete(session)
          if (task?.id === assignment.taskID) tasks.delete(session)
          trustedSessions.delete(session)
        }
        return summary
      }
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
      executions.delete(session)
      const active = activeAssignments.get(session)
      activeAssignments.delete(session)
      if (active && assignments.get(active)?.state === "active") assignments.delete(active)
      for (const [key, entry] of dispatches) {
        if (entry.ownerSession === session) dispatches.delete(key)
      }
      trustedSessions.delete(session)
    },
  }
}
