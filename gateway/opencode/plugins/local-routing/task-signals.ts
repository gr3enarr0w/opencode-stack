import { Buffer } from "node:buffer"
import { createHash, randomUUID } from "node:crypto"

export function requiresCoordination(text: string, developerFiles: string[], testFiles: string[]): boolean {
  if (!Array.isArray(developerFiles) || !Array.isArray(testFiles) || !developerFiles.length || !testFiles.length) return false
  const clean = (file: string) => file.replace(/^\.\//, "").replace(/\.$/, "")
  const token = /[A-Za-z0-9_./-]+/g
  const named = new Set((String(text).match(token) ?? []).map(clean))
  if (developerFiles.some((file) => named.has(clean(file))) && testFiles.some((file) => named.has(clean(file)))) return true
  return requestsTestChanges(text)
}

export function requestsTestChanges(text: string): boolean {
  return String(text).split(/[.!?\n;]+/).some((sentence) => /\b(?:add|write|update|create|extend)\s+(?:(?:a|the|new|unit|regression)\s+){0,2}(?:tests?|regressions?|coverage)\b/i.test(sentence)
    && !/\b(?:without|not|never|don'?t|doesn'?t|won'?t|no|later|defer(?:red)?|eventually|skip|avoid)\b/i.test(sentence))
}

const FILE_ACTION_WORDS = "set|update|change|edit|modify|write|create|add|increment|decrement|adjust|replace|make|ensure|derive|compute|calculate|recompute|produce|generate|store|record|populate"
const FILE_ACTION = new RegExp(`\\b(?:${FILE_ACTION_WORDS})\\b`, "i")
const CLAUSE_BREAK = new RegExp(
  ` *,? ?(?:and +)?then +| *, *(?=(?:${FILE_ACTION_WORDS})\\b)| +and +(?=(?:${FILE_ACTION_WORDS})\\b)`,
  "i",
)
const PATH_CANDIDATE = /^(?:[A-Za-z0-9_.-]+\/)*[A-Za-z0-9_.-]+\.[A-Za-z][A-Za-z0-9]*$/
const PROHIBITION = "do not|don'?t|never|must not|should not|cannot|can'?t|won'?t|avoid|skip"
const FILE_PROHIBITION = new RegExp(
  `^\\s*(?:${PROHIBITION})\\b`
  + `|\\b(?:${PROHIBITION})\\b[^.!?;\\n]{0,60}\\b(?:change|update|edit|modify|set|write|alter|touch|create|add|delete|remove)\\b`
  + "|\\b(?:keep|leave|preserve)\\b[^.!?;\\n]{0,60}\\b(?:unchanged|untouched|as is|same)\\b"
  + "|\\bchange nothing\\b",
  "i",
)
const RESULT_DEPENDENCY = new RegExp(
  "\\b(?:resulting"
  + "|results?\\s+(?:of|from)"
  + "|(?:sum|total|combined|aggregate)\\s+(?:of|from|across)"
  + "|based\\s+on|derived?\\s+from"
  + "|(?:updated|new|final)\\s+(?:values?|counts?|numbers?|totals?|sums?|results?)"
  + "|(?:these|those|their)\\s+(?:values?|counts?|numbers?|totals?|sums?|results?)"
  + "|equals?\\s+(?:the\\s+)?(?:sum|total|combined)"
  + "|reflect(?:s|ing)?\\s+(?:the\\s+)?(?:result|sum|total|combined|aggregate)"
  + "|after\\s+(?:updating|changing|setting|editing|writing)"
  + "|once\\s+(?:updated|changed|set|edited|written))\\b",
  "i",
)

export type ProducerConsumerGraph = Readonly<{ consumer: string; producers: readonly string[] }>

function pathCandidates(clause: string) {
  const found = new Set<string>()
  for (const raw of clause.split(/ +/)) {
    let token = raw.replace(/^[`"'({\[<]+/, "").replace(/[`"')}\]>,;:!?.]+$/, "")
    while (token.startsWith("./")) token = token.slice(2)
    if (!PATH_CANDIDATE.test(token)) continue
    if (token.split("/").some((part) => !part || part === "." || part === "..")) continue
    found.add(token)
  }
  return [...found]
}

export function producerConsumerGraph(text: string): ProducerConsumerGraph | undefined {
  const normalized = String(text).replace(/[^\S\r\n]+/g, " ")
  const clauses = normalized
    .split(/(?<=[.!?])(?:\s+|$)|\n+|;+/)
    .flatMap((sentence) => sentence.split(CLAUSE_BREAK))
    .map((clause) => ({
      files: pathCandidates(clause),
      action: FILE_ACTION.test(clause),
      dependent: RESULT_DEPENDENCY.test(clause),
      prohibited: FILE_PROHIBITION.test(clause),
    }))
    .filter((clause) => clause.files.length > 0 && !clause.prohibited)
  const dependent = clauses.filter((clause) => clause.action && clause.dependent && clause.files.length === 1)
  if (dependent.length !== 1) return
  const consumer = dependent[0].files[0]
  const producers = new Set<string>()
  for (const clause of clauses) {
    if (clause === dependent[0] || !clause.action) continue
    if (clause.dependent) return
    for (const file of clause.files) if (file !== consumer) producers.add(file)
  }
  if (producers.size < 2) return
  return Object.freeze({ consumer, producers: Object.freeze([...producers]) })
}

export function requiresProducerConsumerDelegation(text: string): boolean {
  return producerConsumerGraph(text) !== undefined
}

export function createWorkerAssignments(revision?: (path: string) => string) {
  type DispatchMetadata = { briefBytes: number; dispatchOrder: number }
  type Reservation = { path: string; checks: string[]; deps: string[]; dispatch: DispatchMetadata }
  type Scope = {
    task: string; revision: string; calls: Map<string, Reservation | undefined>; paths: Set<string>
    graph?: ProducerConsumerGraph
  }
  type Assignment = Readonly<{
    id: string; owner: string; parent: string; parentSession: string; scopeRevision: string
    dependencies: readonly string[]; criteria: readonly string[]; path: string
  } & DispatchMetadata>
  type Owner = {
    record: Assignment; finished: boolean; blocker?: string; decision?: string
    reviewerFor?: string; reviewer?: Owner; seen: Set<string>
    delivered?: boolean; checks?: readonly string[]
    verificationPending?: boolean; verifier?: boolean; observedRevision?: string; failedVerification?: boolean
  }
  const parents = new Map<string, Scope>()
  const owners = new Map<string, Owner>()
  const retiredReviewers = new Set<string>()
  const sessionLimit = 1024
  const reservationLimit = 256
  const fail = (reason: string): never => { throw new Error(`Worker scope ${reason}`) }
  const requireID = (id: string, label: string) => {
    if (typeof id !== "string" || !id.trim() || id.includes("\0")) fail(`invalid ${label}`)
  }
  const requirePath = (path: string) => {
    if (typeof path !== "string" || /^[a-z]:/i.test(path) || /[\\\x00]/.test(path)
      || path.split("/").some((part) => !part || part === "." || part === "..")) fail("invalid relative path")
  }
  const pathKey = (path: string) => path.replace(/^\.\//, "").toLowerCase()
  const copyGraph = (graph?: ProducerConsumerGraph) => {
    if (!graph) return
    try {
      requirePath(graph.consumer)
      const producers = [...new Set(graph.producers)]
      for (const producer of producers) requirePath(producer)
      if (producers.length < 2 || producers.some((path) => pathKey(path) === pathKey(graph.consumer))) return
      return Object.freeze({ consumer: graph.consumer, producers: Object.freeze(producers) })
    } catch {
      return
    }
  }
  const active = (parentSession: string) => {
    requireID(parentSession, "parent session")
    return parents.get(parentSession) ?? fail("parent is not active")
  }
  const current = (childSession: string, parentSession?: string) => {
    requireID(childSession, "child session")
    const owner = owners.get(childSession) ?? fail("unknown child session")
    const { record } = owner
    if (parentSession !== undefined && record.parentSession !== parentSession) fail("wrong parent session")
    if (parents.get(record.parentSession)?.revision !== record.scopeRevision) fail("stale assignment")
    return owner
  }
  const liveOwner = (childSession: string, parentSession?: string) => {
    const owner = current(childSession, parentSession)
    if (owner.finished) fail("assignment already completed")
    return owner
  }
  const worker = (parentSession: string, childSession: string) => {
    requireID(parentSession, "parent session")
    const owner = current(childSession, parentSession)
    if (!owner.finished || owner.reviewerFor) fail("worker is not awaiting consultation")
    return owner
  }
  const remember = (owner: Owner, kind: "BLOCKED" | "DECISION", report: string) => {
    const prefix = `${kind}: `
    const separator = " | evidence: "
    const split = report.indexOf(separator, prefix.length)
    if (report.length > 1000 || /[\x00\r\n\v\f\x85\u2028\u2029]/.test(report)
      || !report.startsWith(prefix) || split < 0 || !report.slice(split + separator.length).trim()) {
      fail(`invalid ${kind} report`)
    }
    // Evidence changes must not make the same blocker or choice eligible again.
    const text = report.slice(prefix.length, split).normalize("NFKC").trim().replace(/\s+/g, " ").toLowerCase()
    const proof = report.slice(split + separator.length).trim().toLowerCase()
    if (!text) fail(`empty ${kind} report`)
    if (text === "answer" || text === "question" || proof === "proof" || proof === "concrete conflict") fail(`invalid ${kind} report`)
    const key = createHash("sha256").update(`${kind}:${text}`).digest("hex")
    if (owner.seen.has(key)) fail(`repeated ${kind} report`)
    owner.seen.add(key)
    return report
  }
  const revoke = (owner: Owner) => {
    owner.finished = true
    owner.delivered = false
    owner.verificationPending = false
    delete owner.observedRevision
    delete owner.blocker
    delete owner.decision
    if (owner.reviewer) owner.reviewer.finished = true
    delete owner.reviewer
    const reviewed = owner.reviewerFor ? owners.get(owner.reviewerFor) : undefined
    if (reviewed && reviewed.reviewer === owner) {
      delete reviewed.decision
      delete reviewed.reviewer
    }
  }

  const resolve = (parent: string, deps: string[]) => deps.map(id => {
    const owner = worker(parent, id)
    if (!owner.delivered || !owner.observedRevision) fail("dependency not verified")
    let actual: string | undefined
    try { actual = revision?.(owner.record.path) } catch { actual = undefined }
    if (!actual || actual !== owner.observedRevision) fail("dependency revision changed")
    return owner.record.id
  })
  return {
    begin(parentSession: string, parentTaskID: string, graph?: ProducerConsumerGraph) {
      requireID(parentSession, "parent session")
      requireID(parentTaskID, "parent task ID")
      const current = parents.get(parentSession)
      if (current?.task === parentTaskID) {
        if (graph && !current.graph) current.graph = copyGraph(graph)
        return
      }
      if (!current && parents.size >= sessionLimit) fail("parent session limit reached")
      parents.set(parentSession, {
        task: parentTaskID, revision: randomUUID(), calls: new Map(), paths: new Set(), graph: copyGraph(graph),
      })
    },
    reserve(parentSession: string, callID: string, relativePath: string, brief = "") {
      const scope = active(parentSession)
      requireID(callID, "call ID")
      requirePath(relativePath)
      const key = pathKey(relativePath)
      if (scope.calls.has(callID) || scope.paths.has(key)) fail("call ID or path already reserved")
      if (scope.calls.size >= reservationLimit) fail("reservation limit reached")
      const checks: string[] = []
      let deps: string[] = []
      for (const line of brief.split(/[\r\n]/)) {
        const match = /^\s*(Criterion|Depends-on)\s*:(.*)$/i.exec(line)
        if (!match) continue
        const list = match[1].toLowerCase() === "criterion" ? checks : deps
        const value = match[2].trim()
        if (!value || list.includes(value)) fail("empty or duplicate directive")
        list.push(value)
      }
      const graph = scope.graph
      if (graph && relativePath !== graph.consumer && !graph.producers.includes(relativePath)) {
        fail("path outside coordinated assignment")
      }
      if (graph && key === pathKey(graph.consumer)) {
        const expected: string[] = []
        for (const producerPath of graph.producers) {
          const matches: string[] = []
          for (const [session, owner] of owners) {
            if (owner.reviewerFor !== undefined) continue
            const record = owner.record
            if (record.parent !== scope.task || record.parentSession !== parentSession || record.scopeRevision !== scope.revision) continue
            if (pathKey(record.path) === pathKey(producerPath)) matches.push(session)
          }
          if (matches.length === 0) fail("consumer producer session missing")
          if (matches.length !== 1) fail("consumer producer session ambiguous")
          expected.push(matches[0])
        }
        const expectedSet = new Set(expected)
        if (expectedSet.size !== expected.length) fail("consumer producer session ambiguous")
        if (deps.length) {
          if (deps.length !== expectedSet.size || !deps.every((id) => expectedSet.has(id))) {
            fail("consumer dependencies must name exactly all producer sessions; detected consumer should omit Depends-on entirely so the trusted graph binds all verified inputs automatically")
          }
        } else {
          deps = expected
        }
        if (expected.some(id => !owners.get(id)?.delivered)) fail("dependency not verified")
      }
      resolve(parentSession, deps)
      if (!checks.length) checks.push(brief.trim() || relativePath)
      scope.calls.set(callID, {
        path: relativePath, checks, deps,
        dispatch: { briefBytes: Buffer.byteLength(brief, "utf8"), dispatchOrder: scope.calls.size + 1 },
      })
      scope.paths.add(key)
    },
    bind(parentSession: string, callID: string, childSession: string): Assignment {
      const scope = active(parentSession)
      requireID(callID, "call ID")
      requireID(childSession, "child session")
      const { path, checks, deps, dispatch } = scope.calls.get(callID) ?? fail("call has no pending reservation")
      if (owners.has(childSession) || retiredReviewers.has(childSession)) fail("child session already bound")
      if (owners.size + retiredReviewers.size >= sessionLimit) fail("child session limit reached")
      const record = Object.freeze({
        id: randomUUID(), owner: childSession, parent: scope.task, parentSession, scopeRevision: scope.revision,
        dependencies: Object.freeze(resolve(parentSession, deps)), criteria: Object.freeze(checks.map(() => randomUUID())), path,
        ...dispatch,
      })
      scope.calls.set(callID, undefined) // Keep the call ID reserved until the revision changes.
      owners.set(childSession, { record, finished: false, seen: new Set(), checks })
      return record
    },
    criteriaFor(childSession: string) {
      const { record, checks } = current(childSession)
      return Object.freeze(record.criteria.map((id, i) => Object.freeze({ id, text: checks?.[i] ?? record.path })))
    },
    check(childSession: string, relativePath: string): Assignment {
      requirePath(relativePath)
      const { record, reviewerFor } = liveOwner(childSession)
      if (reviewerFor) fail("reviewers are read-only")
      if (record.path !== relativePath) fail("path does not match assignment")
      return record
    },
    finish(parentSession: string, childSession: string, report = ""): Assignment {
      requireID(parentSession, "parent session")
      const owner = liveOwner(childSession, parentSession)
      owner.finished = true
      if (typeof report !== "string") fail("invalid completion report")
      if (owner.reviewerFor) {
        const reviewed = worker(parentSession, owner.reviewerFor)
        if (reviewed.reviewer !== owner) fail("review is no longer authorized")
        if (!owner.verifier) {
          reviewed.decision = remember(reviewed, "DECISION", report)
        } else {
          if (!owner.observedRevision || revision?.(reviewed.record.path) !== owner.observedRevision) fail("verification revision changed")
          if (/^VERIFIED: +\S[^\r\n]*$/.test(report)) {
            reviewed.observedRevision = owner.observedRevision
            reviewed.delivered = true
            reviewed.verificationPending = false
          } else if (/^FAILED: +\S[^\r\n]*$/.test(report)) {
            if (reviewed.failedVerification) fail("verification already failed")
            reviewed.decision = report
            reviewed.failedVerification = true
            reviewed.verificationPending = false
          } else fail("invalid verification report")
        }
      } else if (/^\s*BLOCKED\b/i.test(report)) {
        if (owner.seen.size >= 4) fail("consultation limit reached")
        owner.blocker = remember(owner, "BLOCKED", report)
      } else if (/^DELIVERED: +\S/.test(report)) {
        owner.delivered = false
        owner.verificationPending = true
      }
      return owner.record
    },
    review(parentSession: string, workerSession: string, reviewerSession: string): Assignment {
      const owner = worker(parentSession, workerSession)
      if (!owner.blocker && !owner.verificationPending) fail("no blocker available")
      if (owner.reviewer) fail("review already active")
      requireID(reviewerSession, "reviewer session")
      if (owners.has(reviewerSession) || parents.has(reviewerSession) || retiredReviewers.has(reviewerSession)) {
        fail("reviewer session already used")
      }
      if (owners.size + retiredReviewers.size >= sessionLimit) fail("child session limit reached")
      const record = Object.freeze({ ...owner.record, id: randomUUID(), owner: reviewerSession })
      const reviewer: Owner = { record, finished: false, reviewerFor: workerSession, verifier: owner.verificationPending, seen: new Set(), checks: owner.checks }
      owners.set(reviewerSession, reviewer)
      owner.reviewer = reviewer
      delete owner.blocker
      delete owner.observedRevision
      return record
    },
    resume(parentSession: string, workerSession: string): Assignment {
      const owner = worker(parentSession, workerSession)
      if (!owner.decision) fail("no decision available")
      owner.record = Object.freeze({ ...owner.record, id: randomUUID() })
      delete owner.observedRevision
      owner.verificationPending = false
      owner.delivered = false
      delete owner.decision
      delete owner.reviewer
      owner.finished = false
      return owner.record
    },
    verification(parentSession: string, workerSession: string): boolean {
      const owner = current(workerSession, parentSession)
      return owner.finished === true && owner.verificationPending === true && !owner.reviewer
    },
    observedRead(childSession: string, relativePath: string, observed: string): void {
      requirePath(relativePath)
      const owner = liveOwner(childSession)
      if (!owner.verifier || owner.reviewerFor === undefined || owner.record.path !== relativePath) fail("read is not authorized")
      let actual: string | undefined
      try { actual = revision?.(relativePath) } catch { actual = undefined }
      if (typeof observed !== "string" || !observed || !actual || observed !== actual) fail("read revision mismatch")
      owner.observedRevision = observed
    },
    isVerifier(childSession: string): boolean {
      requireID(childSession, "child session")
      return owners.get(childSession)?.verifier === true
    },
    isReviewer(childSession: string): boolean {
      requireID(childSession, "child session")
      return owners.get(childSession)?.reviewerFor !== undefined
    },
    blocker(parentSession: string, workerSession: string): string {
      return worker(parentSession, workerSession).blocker ?? fail("no blocker available")
    },
    decision(parentSession: string, workerSession: string): string {
      return worker(parentSession, workerSession).decision ?? fail("no decision available")
    },
    cancel(parentSession: string, childSession: string) {
      requireID(parentSession, "parent session")
      revoke(current(childSession, parentSession))
    },
    lookup(childSession: string): Assignment | undefined {
      requireID(childSession, "child session")
      return owners.get(childSession)?.record
    },
    isParent(sessionID: string): boolean {
      requireID(sessionID, "session ID")
      return parents.has(sessionID)
    },
    forget(parentSession: string) {
      requireID(parentSession, "parent session")
      parents.delete(parentSession) // Retain owners so stale workers remain identifiable.
    },
    removeOwner(childSession: string) {
      requireID(childSession, "child session")
      const owner = owners.get(childSession)
      if (!owner) return
      revoke(owner)
      if (owner.reviewerFor) retiredReviewers.add(childSession)
      owners.delete(childSession)
    },
  }
}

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
    background?: Set<string>
    resultVersion?: number
    backgroundOverflow?: boolean
    dispatched?: boolean
  }

  type ExecutionWaiter = {
    session: string
    taskID: string
    scopeRevision: string
    timer?: ReturnType<typeof setTimeout>
    settled: boolean
    resolve: (ready: boolean) => void
  }

  const MAX_APPROVALS = 256
  const MAX_ASSIGNMENTS = 256
  const MAX_DISPATCHES = 256
  const MAX_EXECUTION_WAITERS = 256
  const EXECUTION_WAIT_MS = 100

  const tasks = new Map<string, Task>()
  const parents = new Map<string, Task>()
  const trusted = options.trustedAssignments !== undefined && options.trustedAssignments !== false
  const approvedRevisions = new Set<string>()
  const assignments = new Map<string, Assignment>()
  const activeAssignments = new Map<string, string>()
  const executions = new Map<string, {
    ownerSession: string; scopeRevision: string; taskID: string; startedAt: number; resultVersion: number; ambiguous?: boolean
  }>()
  const executionEvents = new Set<string>()
  const executionWatermarks = new Map<string, number>()
  const dispatches = new Map<string, { ownerSession: string; taskID: string }>()
  const trustedSessions = new Set<string>()
  const nativeChildren = new Map<string, { parentSession: string; parentTask?: string }>()
  const waiters = new Set<ExecutionWaiter>()

  function waitingForBackground(assignment: Assignment, resultVersion: number) {
    return assignment.backgroundOverflow || !!assignment.background?.size || (assignment.resultVersion ?? 0) !== resultVersion
  }

  function settleChild(session: string) {
    const parentID = nativeChildren.get(session)?.parentTask
    const parent = parentID ? assignments.get(parentID) : undefined
    if (parent?.background?.delete(session)) parent.resultVersion = (parent.resultVersion ?? 0) + 1
  }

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
      if (!validParent(normalized.parentAssignment, normalized.ownerSession)) {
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
    failWaiters(assignment.ownerSession)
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

  function validParent(taskID: string, ownerSession: string) {
    const seen = new Set([ownerSession])
    let id: string | null = taskID
    while (id !== null) {
      const parent: Assignment | undefined = assignments.get(id)
      if (!parent || parent.state !== "active" || seen.has(parent.ownerSession) ||
          activeAssignments.get(parent.ownerSession) !== id || !approvedRevisions.has(parent.scopeRevision) ||
          !dependenciesMet(parent.dependencies)) return false
      seen.add(parent.ownerSession)
      id = parent.parentAssignment
    }
    return true
  }

  function dispatchRejection(assignment: Assignment, input: DispatchAssignmentInput) {
    const activeID = activeAssignments.get(input.ownerSession)
    if (assignment.ownerSession !== input.ownerSession ||
        (assignment.state === "active" ? activeID !== assignment.taskID : activeID !== undefined)) return "owner_changed"
    if (!approvedRevisions.has(assignment.scopeRevision)) return "scope_changed"
    if (assignment.parentAssignment !== (input.parentAssignment ?? null) ||
        (assignment.parentAssignment !== null && !validParent(assignment.parentAssignment, input.ownerSession))) {
      return "parent_unavailable"
    }
    if (!dependenciesMet(assignment.dependencies)) return "dependencies_unmet"
  }

  function validNativeLink(assignment: Assignment) {
    const link = nativeChildren.get(assignment.ownerSession)
    return !link || (link.parentTask !== undefined && assignment.parentAssignment === link.parentTask &&
      activeAssignments.get(link.parentSession) === link.parentTask && validParent(link.parentTask, assignment.ownerSession))
  }

  function activeAssignment(session: string) {
    const assignment = ownedAssignment(session)
    if (!assignment || !approvedRevisions.has(assignment.scopeRevision) || !dependenciesMet(assignment.dependencies)) return
    if (!validNativeLink(assignment)) return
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

  function settleWaiter(waiter: ExecutionWaiter, ready: boolean) {
    if (waiter.settled) return
    waiter.settled = true
    if (waiter.timer !== undefined) clearTimeout(waiter.timer)
    waiters.delete(waiter)
    waiter.resolve(ready)
  }

  function failWaiters(session: string) {
    for (const waiter of [...waiters]) {
      if (waiter.session === session) settleWaiter(waiter, false)
    }
  }

  function failWaitersForScope(revision: string) {
    for (const waiter of [...waiters]) {
      if (waiter.scopeRevision === revision) settleWaiter(waiter, false)
    }
  }

  function wakeWaiters(session: string) {
    for (const waiter of [...waiters]) {
      if (waiter.session !== session) continue
      const active = activeAssignment(session)
      const record = executions.get(session)
      const execution = readExecutionContext(session)
      const ready = !!active && !!record && !record.ambiguous &&
        record.ownerSession === session && record.taskID === waiter.taskID &&
        record.scopeRevision === waiter.scopeRevision &&
        active.taskID === waiter.taskID && active.scopeRevision === waiter.scopeRevision &&
        execution?.sessionID === session && execution.taskID === waiter.taskID &&
        approvedRevisions.has(waiter.scopeRevision)
      settleWaiter(waiter, ready)
    }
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
      const removed = approvedRevisions.delete(revision)
      if (removed) failWaitersForScope(revision)
      return removed
    },

    dispatchAssignment(input: DispatchAssignmentInput): DispatchAssignmentResult {
      if (!trusted || !sessionID.test(input.ownerSession)) return { rejected: "invalid_assignment" }
      const ownerSession = input.ownerSession
      const child = nativeChildren.get(ownerSession)
      if (child && (!child.parentTask || child.parentTask !== input.parentAssignment ||
          activeAssignments.get(child.parentSession) !== child.parentTask)) return { rejected: "parent_unavailable" }
      const messageID = typeof input.messageID === "string" && input.messageID.length > 0 && input.messageID.length <= 256
        ? input.messageID : undefined
      const dispatchKey = messageID
      if (dispatchKey !== undefined) {
        const remembered = dispatches.get(dispatchKey)
        if (remembered) {
          if (remembered.ownerSession !== ownerSession) return { rejected: "owner_changed" }
          const assignment = assignments.get(remembered.taskID)
          if (assignment) {
            const rejected = dispatchRejection(assignment, input)
            if (rejected) return { rejected }
            return { taskID: assignment.taskID, assignment: snapshot(assignment), duplicate: true }
          }
          return { rejected: "stale_dispatch" }
        }
      }
      const activeID = activeAssignments.get(ownerSession)
      if (activeID !== undefined) {
        const active = assignments.get(activeID)
        if (active && active.state === "active" && active.ownerSession === ownerSession) {
          const rejected = dispatchRejection(active, input)
          if (rejected) return { rejected }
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
      const assignment = assignments.get(result.assignment.taskID)
      if (assignment) assignment.dispatched = true
      if (dispatchKey !== undefined) rememberDispatch(dispatchKey, ownerSession, result.assignment.taskID)
      return { taskID: result.assignment.taskID, assignment: result.assignment }
    },

    parentAssignmentFor(session: string): string | null {
      return nativeChildren.get(session)?.parentTask ?? null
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
      if (!dependenciesMet(assignment.dependencies) || !validNativeLink(assignment)) return
      if (assignment.parentAssignment !== null && !assignments.has(assignment.parentAssignment)) return
      if (waitingForBackground(assignment, executions.get(assignment.ownerSession)?.resultVersion ?? 0)) return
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
      settleChild(assignment.ownerSession)
      failWaiters(assignment.ownerSession)
      return snapshot(assignment)
    },

    waitForExecution(input: { sessionID: string; kind: string; model: string }): Promise<boolean> | undefined {
      if (!trusted) return
      if (input.kind !== "primary") return
      if (!["work", "auto"].includes(input.model)) return
      if (!sessionID.test(input.sessionID)) return
      const active = activeAssignment(input.sessionID)
      if (!active) return
      if (executions.has(input.sessionID)) return
      if (waiters.size >= MAX_EXECUTION_WAITERS) return Promise.resolve(false)
      const session = input.sessionID
      return new Promise<boolean>((resolve) => {
        const waiter: ExecutionWaiter = {
          session,
          taskID: active.taskID,
          scopeRevision: active.scopeRevision,
          settled: false,
          resolve,
        }
        waiter.timer = setTimeout(() => settleWaiter(waiter, false), EXECUTION_WAIT_MS)
        waiters.add(waiter)
      })
    },

    startExecution(session: string, event?: ExecutionEnvelope): ExecutionStart | undefined {
      if (!trusted || !sessionID.test(session)) return
      const assignment = ownedAssignment(session)?.taskID
      const record = executions.get(session)
      const rejected = (reason: string) => {
        failWaiters(session)
        return assignment ? { taskID: assignment, rejected: reason } : undefined
      }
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
      if (!active) {
        failWaiters(session)
        return
      }
      executions.set(session, {
        ownerSession: session, scopeRevision: active.scopeRevision, taskID: active.taskID, startedAt: event.created,
        resultVersion: active.resultVersion ?? 0,
      })
      advanceWatermark(session, event.created)
      wakeWaiters(session)
      return { sessionID: session, taskID: active.taskID, startedAt: event.created }
    },

    executionContext(session: string): TrustedExecution | undefined {
      return readExecutionContext(session)
    },

    attachHelper(session: string, parent: string, event?: ExecutionEnvelope) {
      if (trusted) {
        if (!sessionID.test(session) || !sessionID.test(parent) || session === parent || nativeChildren.has(session)) return
        if (event !== undefined && (!validEnvelope(event) || !rememberExecutionEvent(event.id))) return
        const parentAssignment = activeAssignment(parent)
        const child = ownedAssignment(session)
        const eligibleChild = child && activeAssignment(session)
        if (nativeChildren.size >= MAX_ASSIGNMENTS) {
          if (parentAssignment) parentAssignment.backgroundOverflow = true
          return
        }
        const link: { parentSession: string; parentTask?: string } = { parentSession: parent }
        nativeChildren.set(session, link)
        if (!parentAssignment || !validParent(parentAssignment.taskID, session)) return
        if (child) {
          if (!eligibleChild || (child.parentAssignment !== parentAssignment.taskID &&
              !(child.dispatched && child.parentAssignment === null && !executions.has(session)))) return
          // The early prompt already owns a task ID; only the trusted creation event can link it.
          child.parentAssignment = parentAssignment.taskID
        }
        link.parentTask = parentAssignment.taskID
        const pending = parentAssignment.background ??= new Set()
        pending.add(session)
        return
      }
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
      const execution = trusted ? readExecutionContext(input.sessionID) : undefined
      if (trusted && trustedSessions.has(input.sessionID) && !execution) return
      let task: Task | undefined
      let taskID: string | undefined
      if (helper) {
        if (trusted) {
          const parentTask = nativeChildren.get(input.sessionID)?.parentTask
          const parent = parentTask ? assignments.get(parentTask) : undefined
          if (!parent || parent.state !== "active" || !validParent(parent.taskID, input.sessionID)) return
          taskID = parent.taskID
        } else {
          task = parents.get(input.sessionID) ?? tasks.get(input.sessionID)
          taskID = task?.id
        }
      } else {
        task = tasks.get(input.sessionID)
        taskID = task?.id
      }
      if (!taskID) return
      if (execution && !helper && input.kind === "primary") {
        const active = activeAssignment(input.sessionID)
        const record = executions.get(input.sessionID)
        if (active && record?.taskID === active.taskID && active.taskID === taskID) {
          record.resultVersion = active.resultVersion ?? 0
        }
      }
      const result: RequestMetadata = {
        session: input.sessionID,
        task: taskID,
        kind: helper && input.kind === "primary" ? "helper" : input.kind,
      }
      if (!helper && input.kind === "primary" && task?.outcome && !task.acknowledged) {
        result.outcome = task.outcome.type
        result.outcomeID = task.outcome.id
      }
      return result
    },

    telemetryRequest(input: { sessionID: string; kind: string; model: string; url: string }): RequestMetadata | undefined {
      if (trusted) return
      let url: URL
      try {
        url = new URL(input.url)
      } catch {
        return
      }
      if (url.origin !== LOCAL_LITELLM_ORIGIN || !url.pathname.startsWith("/v1/")) return
      if (!sessionID.test(input.sessionID)) return
      if (!["work", "auto"].includes(input.model)) return
      if (input.kind !== "primary" && input.kind !== "compaction") return
      return { session: input.sessionID, task: randomUUID(), kind: input.kind }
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
        if (!dependenciesMet(assignment.dependencies) || !validNativeLink(assignment)) return rejected("dependency_changed")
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
        if (waitingForBackground(assignment, record.resultVersion)) {
          return execution === "succeeded" ? undefined : summary
        }
        settleChild(session)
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
      failWaiters(session)
      settleChild(session)
      nativeChildren.delete(session)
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
