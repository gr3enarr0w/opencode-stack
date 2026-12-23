import { randomUUID } from "node:crypto"
import { lstatSync } from "node:fs"
import { access, appendFile, mkdir, readFile, rename, rm, writeFile } from "node:fs/promises"
import { homedir } from "node:os"
import { dirname, isAbsolute, join, normalize, relative, resolve } from "node:path"
import { Plugin } from "@opencode/plugin"
import { keepFreeAtBudgetCap } from "./free-budget-fallback.ts"
import { createTaskSignals, createWorkerAssignments, FREE_REPO_AGENT, FREE_REPO_MODEL, requiresCoordination, requestsTestChanges, TASK_FIELD } from "./task-signals.ts"

function taskSignalsOptions(options: unknown) {
  const source = options && typeof options === "object" ? options as Record<string, unknown> : {}
  const selected: Record<string, unknown> = {}
  if (source.trustedAssignments !== undefined) selected.trustedAssignments = source.trustedAssignments
  for (const key of ["approvedScopeRevisions", "scopeRevision", "criteria", "dependencies",
    "trustedScopeRevision", "trustedCriteria", "trustedDependencies"]) {
    if (source[key] !== undefined) selected[key] = source[key]
  }
  return selected as unknown as Parameters<typeof createTaskSignals>[0]
}

function sprintCheckpointPath(sessionID: string) {
  if (!/^ses_[A-Za-z0-9]{1,128}$/.test(sessionID)) return undefined
  const stateDirectory = process.env.XDG_STATE_HOME || join(homedir(), ".local", "state")
  return join(stateDirectory, "opencode", "sprint-handoffs", `${sessionID}.md`)
}

function redactCredentialLines(summary: string) {
  const credential = /(?:bearer\s+\S+|(?:api[\s_-]?key|password|secret|(?:access|refresh)[\s_-]?token)\s*[:=]\s*\S+|\b(?:sk-(?:proj-)?|sk-ant-|gh[pousr]_|github_pat_|xox[baprs]-)[a-z\d_-]{8,}|\beyJ[a-z\d_-]+\.[a-z\d_-]+\.[a-z\d_-]+|:\/\/[^\/\s:@]+:[^\/\s@]+@)/i
  let block: "key" | "```" | "~~~" | undefined
  return summary.trim().split("\n").flatMap((line) => {
    const fence = /^\s*(```|~~~)/.exec(line)?.[1]
    if (block) {
      if (block === "key" ? /-----END [^-]*PRIVATE KEY-----/.test(line) : fence === block) {
        block = undefined
      }
      return []
    }
    if (/-----BEGIN [^-]*PRIVATE KEY-----/.test(line) || fence === "```" || fence === "~~~") {
      block = fence === "```" || fence === "~~~" ? fence : "key"
      return ["- [Verbatim block omitted]"]
    }
    return credential.test(line) ? ["- [Credential detail omitted]"] : [line]
  }).join("\n")
}

const checkpointStart = "<!-- OpenCode native checkpoint -->"
const checkpointEnd = "<!-- End OpenCode native checkpoint -->"

function normalizedWritePath(input: unknown) {
  if (!input || typeof input !== "object") return undefined
  const path = (input as { path?: unknown }).path
  if (typeof path !== "string" || path.length === 0) return undefined
  return normalize(isAbsolute(path) ? path : resolve(path))
}

async function saveSprintCheckpoint(path: string, summary: string) {
  const safeSummary = redactCredentialLines(summary).replaceAll(checkpointStart, "").replaceAll(checkpointEnd, "")
  if (!safeSummary || Buffer.byteLength(safeSummary) > 64 * 1024) return
  await mkdir(dirname(path), { mode: 0o700, recursive: true })
  let existing = "# Sprint handoff"
  try {
    existing = await readFile(path, "utf8")
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error
  }
  const start = existing.indexOf(checkpointStart)
  const end = existing.indexOf(checkpointEnd, Math.max(start, 0))
  const milestones = start === -1 || end === -1
    ? existing.trimEnd()
    : (existing.slice(0, start) + existing.slice(end + checkpointEnd.length)).trimEnd()
  const body = `${milestones}\n\n${checkpointStart}\n${safeSummary}\n${checkpointEnd}\n`
  const temporary = `${path}.${randomUUID()}.tmp`
  try {
    await writeFile(temporary, body, { flag: "wx", mode: 0o600 })
    await rename(temporary, path)
  } finally {
    await rm(temporary, { force: true })
  }
}

export default Plugin.define({
  id: "local-routing",
  async setup(ctx) {
    const consecutiveFailures = new Map<string, number>()
    const deniedWrites = new Map<string, string>()
    const deniedWriteKey = (sessionID: string, agent: string) => `${sessionID}\u0000${agent}`
    const rememberDeniedWrite = (sessionID: string, agent: string, path: string) => {
      const key = deniedWriteKey(sessionID, agent)
      deniedWrites.delete(key)
      deniedWrites.set(key, path)
      while (deniedWrites.size > 256) {
        const oldest = deniedWrites.keys().next().value
        if (oldest === undefined) break
        deniedWrites.delete(oldest)
      }
    }
    const isRepeatedDeniedWrite = (sessionID: string, agent: string, tool: string, path: string) => {
      if (tool !== "write" && tool !== "edit") return false
      if (agent !== "stack-developer" && agent !== "stack-tester") return false
      return deniedWrites.get(deniedWriteKey(sessionID, agent)) === path
    }
    const forgetDeniedWrites = (sessionID: string) => {
      for (const key of deniedWrites.keys()) {
        if (key.startsWith(`${sessionID}\u0000`)) deniedWrites.delete(key)
      }
    }
    const options = ctx.options && typeof ctx.options === "object"
      ? ctx.options as unknown as Record<string, unknown> : {}
    const routingSignals = options.routingSignals === true
    const trustedDispatch = routingSignals && options.trustedAssignments !== undefined && options.trustedAssignments !== false
    const signals = createTaskSignals(taskSignalsOptions(options))
    const workers = createWorkerAssignments()
    const freshWorkerContexts = new Set<string>()
    const acceptedWorkerResults = new Map<string, string>()
    const traceWorker = async (phase: "bound" | "completed" | "withheld", childID: string) => {
      try {
        const record = workers.lookup(childID)
        if (!record) return
        const directory = join(process.env.XDG_STATE_HOME || join(homedir(), ".local", "state"), "opencode", "routing")
        const path = join(directory, "workers.jsonl")
        await mkdir(directory, { recursive: true, mode: 0o700 })
        const line = JSON.stringify({
          at: new Date().toISOString(),
          phase,
          id: record.id,
          owner: record.owner,
          parent: record.parent,
          scopeRevision: record.scopeRevision,
          criteria: record.criteria,
          dependencies: record.dependencies,
        }) + "\n"
        await appendFile(path, line, { mode: 0o600 })
      } catch {
        console.warn("local-routing: worker trace unavailable")
      }
    }
    const budgetFallback = keepFreeAtBudgetCap()
    const subscription = new AbortController()

    if (routingSignals) {
      await ctx.session.hook("context", (event) => {
        if (event.agent !== "build" && event.agent !== "general") return
        freshWorkerContexts.delete(event.sessionID)
        freshWorkerContexts.add(event.sessionID)
        if (freshWorkerContexts.size > 4096) {
          const oldest = freshWorkerContexts.values().next().value
          if (oldest !== undefined) freshWorkerContexts.delete(oldest)
        }
      })
      await ctx.session.hook("prompt", (event) => {
        freshWorkerContexts.delete(event.sessionID)
        forgetDeniedWrites(event.sessionID)
        workers.forget(event.sessionID)
        if (!trustedDispatch) {
          event.metadata = { ...event.metadata, [TASK_FIELD]: randomUUID() }
          return
        }
        const details = event as unknown as { messageID?: unknown }
        const parentAssignment = signals.parentAssignmentFor(event.sessionID)
        const dispatched = signals.dispatchAssignment({
          ownerSession: event.sessionID,
          messageID: typeof details.messageID === "string" ? details.messageID : undefined,
          parentAssignment,
        })
        if (dispatched.assignment && dispatched.taskID) {
          event.metadata = { ...event.metadata, [TASK_FIELD]: dispatched.taskID }
        }
      })
      await ctx.session.hook("experimental.model.resolve", (event) => {
        if (event.agent === FREE_REPO_AGENT) {
          event.model = { ...event.model, id: FREE_REPO_MODEL as typeof event.model.id, variant: undefined }
        }
      }, { providerID: "local-gateway" })
      await ctx.session.hook("context", async (event) => {
        signals.activate(event.sessionID, event.messages)
        const latestUserText = () => {
          const message = [...event.messages].reverse().find((item) =>
            item?.role === "user" && !(Array.isArray(item.content)
              && item.content.some((part) => part?.type === "text"
                && typeof part.text === "string" && part.text.startsWith("<background-result"))))
          return (Array.isArray(message?.content) ? message.content : [])
            .filter((part) => part?.type === "text" && typeof part.text === "string")
            .map((part) => part.text as string).join("\n")
        }
        if (event.agent === "stack-auto") {
          const rulesFor = async (agentID: string) => {
            const rules = (await ctx.agent.get({ agentID })).data.permissions
            return rules.slice(1 + rules.findLastIndex((r) =>
              r.action === "*" && r.resource === "*" && r.effect === "deny"))
          }
          const editsFor = async (agentID: string) => (await rulesFor(agentID))
            .filter((r) => r.action === "edit" && (r.effect === "allow" || r.effect === "ask")
              && typeof r.resource === "string").map((r) => r.resource as string)
          if (requiresCoordination(latestUserText(), await editsFor("stack-developer"), await editsFor("stack-tester"))) {
            delete event.tools.edit
            delete event.tools.write
          }
        }
        if (event.agent === "build" && event.model.id === "auto" && options.adaptiveDelivery !== false
            && event.tools.subagent && event.tools.edit) {
          // Native build and general share permissions except question; skip if they diverge or lookup fails.
          try {
            const [buildAgent, generalAgent] = await Promise.all([
              ctx.agent.get({ agentID: "build" }),
              ctx.agent.get({ agentID: "general" }),
            ])
            const comparablePermissions = (agent: typeof buildAgent) => agent.data.permissions
              .filter((permission) => permission.action !== "question")
              .map((permission) => [permission.action, permission.resource, permission.effect])
            if (JSON.stringify(comparablePermissions(buildAgent))
                !== JSON.stringify(comparablePermissions(generalAgent))) return
          } catch {
            return
          }
          const readOnlyParent = requestsTestChanges(latestUserText())
          if (readOnlyParent) {
            if (!trustedDispatch) {
              const assignment = [...event.messages].reverse().find((item) =>
                item?.role === "user" && !(item.metadata as Record<string, unknown> | undefined)?.childID)
              const taskID = (assignment?.metadata as Record<string, unknown> | undefined)?.[TASK_FIELD]
              if (typeof taskID !== "string") throw new Error("Worker scope missing task")
              workers.begin(event.sessionID, taskID)
              const seen = new Set<string>()
              for (const message of event.messages) {
                if (message?.role !== "user") continue
                const metadata = message.metadata as Record<string, unknown> | undefined
                if (metadata?.source !== "subagent" || typeof metadata.childID !== "string") continue
                const { childID } = metadata
                try {
                  if (seen.has(childID)) throw new Error("duplicate worker result")
                  seen.add(childID)
                  if (metadata.state !== "completed") throw new Error("worker did not complete")
                  const record = workers.lookup(childID)
                  if (!record || record.parent !== taskID || record.parentSession !== event.sessionID) {
                    throw new Error("foreign or stale worker assignment")
                  }
                  if (acceptedWorkerResults.get(childID) === record.id) continue
                  workers.finish(event.sessionID, childID)
                  acceptedWorkerResults.set(childID, record.id)
                  await traceWorker("completed", childID)
                } catch (error) {
                  const reason = error instanceof Error ? error.message : "worker result rejected"
                  message.content = [{ type: "text", text: "Worker scope result withheld: " + reason }]
                  const metadata = message.metadata as Record<string, unknown>
                  if (typeof metadata.childID === "string") await traceWorker("withheld", metadata.childID)
                }
              }
            }
            const allowed = new Set(["read", "grep", "glob", "question", "subagent"])
            for (const tool of Object.keys(event.tools)) {
              if (!allowed.has(tool)) delete event.tools[tool]
            }
          }
          event.system.push({
            type: "text",
            text: "Auto delivery: Discover only relevant source and test paths. Keep direct single edits for ordinary requests; delegate disjoint independent deliverables to fresh native general workers (agent `general`) in parallel with compact exact-path assignments. Wait for both before reviewing. Respect existing permissions. Ask for missing scope. Stop on denial, never retry via another tool or agent."
              + (readOnlyParent
                ? " Read-only coordinator. Discover only relevant source and test paths with glob/grep/read. Never call edit, write, execute or shell yourself. For independent code and test edits send TWO subagent calls in the SAME response, agent general for each. One worker owns source only, another owns tests only. Never combine them. Give each its exact path, objective, evidence and expected result. Wait for both before reviewing. Use fresh general workers only. Every subagent call description must be EXACTLY 'EDIT <single workspace-relative path>', for example EDIT calc.py, with no other text. Put all details in the prompt."
                : ""),
          })
        }
        const record = workers.lookup(event.sessionID)
        if (record) {
          const allowed = new Set(["read", "glob", "grep", "write", "edit"])
          for (const tool of Object.keys(event.tools)) {
            if (!allowed.has(tool)) delete event.tools[tool]
          }
          event.system.push({
            type: "text",
            text: `[Auto scoped worker] You may edit only ${record.path}.`,
          })
        } else if (event.agent === "general" && event.messages.some((message) =>
          message?.role === "user" && (Array.isArray(message.content) ? message.content : []).some((part) =>
            part?.type === "text" && typeof part.text === "string" && part.text.includes("[Auto scoped worker]")))) {
          throw new Error("Worker scope missing for marked general worker")
        }
        if (event.agent !== FREE_REPO_AGENT) return
        for (const tool of Object.keys(event.tools)) {
          if (tool !== "read" && tool !== "grep" && tool !== "glob") delete event.tools[tool]
        }
      }, { providerID: "local-gateway" })

      const observeExecutions = async () => {
        const state = process.env.XDG_STATE_HOME || join(homedir(), ".local", "state")
        const directory = join(state, "opencode", "routing")
        for await (const event of ctx.event.subscribe({
          types: ["session.created", "session.deleted", "session.execution.started",
            "session.execution.succeeded", "session.execution.failed", "session.execution.interrupted"],
          signal: subscription.signal,
        })) {
          if (event.type === "session.created") {
            if (event.data.parentID) {
              signals.attachHelper(event.data.sessionID, event.data.parentID,
                event as unknown as { id: string; created: number })
            }
            continue
          }
          if (event.type === "session.deleted") {
            freshWorkerContexts.delete(event.data.sessionID)
            forgetDeniedWrites(event.data.sessionID)
            workers.forget(event.data.sessionID)
            workers.removeOwner(event.data.sessionID)
            acceptedWorkerResults.delete(event.data.sessionID)
            signals.remove(event.data.sessionID)
            continue
          }
          if (event.type === "session.execution.started") {
            signals.startExecution(event.data.sessionID, event as unknown as { id: string; created: number })
            continue
          }
          const execution = event.type === "session.execution.succeeded" ? "succeeded" :
            event.type === "session.execution.failed" ? "failed" : "interrupted"
          const outcome = signals.finished(event.data.sessionID, execution,
            event as unknown as { id: string; created: number })
          if (!outcome) continue
          try {
            await mkdir(directory, { mode: 0o700, recursive: true })
            await appendFile(join(directory, "outcomes.jsonl"),
              JSON.stringify({ at: new Date().toISOString(), ...outcome }) + "\n", { mode: 0o600 })
          } catch {
            console.warn("Could not save local routing outcome metadata.")
          }
        }
      }
      void observeExecutions().catch(() => {
        if (!subscription.signal.aborted) console.warn("The local routing outcome subscription ended unexpectedly.")
      })
    }
    await ctx.tool.hook("execute.before", (event) => {
      if (routingSignals && typeof event.sessionID === "string") {
        // Native plugin reload can drop worker guards between context and tool execution.
        if (options.adaptiveDelivery !== false && !trustedDispatch
            && (event.agent === "build" || event.agent === "general")
            && !["read", "glob", "grep", "question"].includes(event.tool) && !freshWorkerContexts.has(event.sessionID)) {
          throw new Error("Worker scope missing after reload; request fresh classification before dispatch or edits")
        }
        const path = normalizedWritePath(event.input)
        if (path !== undefined && isRepeatedDeniedWrite(event.sessionID, event.agent, event.tool, path)) {
          throw new Error("Repeated denied write blocked")
        }
        if (workers.isParent(event.sessionID)) {
          const allowed = new Set(["read", "grep", "glob", "question", "subagent"])
          if (!allowed.has(event.tool)) throw new Error("Worker scope: parent may only read, search, question, or delegate")
          if (event.tool === "subagent") {
            const input = event.input as Record<string, unknown>
            const match = typeof input?.description === "string" ? /^EDIT ([^\n\r]+)$/.exec(input.description) : null
            if (input?.agent !== "general" || "sessionID" in input || !match) {
              throw new Error("Worker scope: subagent requires fresh general and description 'EDIT <path>'")
            }
            workers.reserve(event.sessionID, event.id, match[1])
            input.prompt = `${typeof input.prompt === "string" ? input.prompt : ""}\n[Auto scoped worker]`
          }
        }
        const record = workers.lookup(event.sessionID)
        if (record) {
          const allowed = new Set(["read", "glob", "grep", "write", "edit"])
          if (!allowed.has(event.tool)) throw new Error("Worker scope: tool not allowed for scoped worker")
          if (event.tool === "write" || event.tool === "edit") {
            const input = event.input as Record<string, unknown>
            if (typeof input?.path !== "string") throw new Error("Worker scope: edit path must be a string")
            const rel = relative(ctx.location.directory, resolve(ctx.location.directory, input.path))
            workers.check(event.sessionID, rel)
            let prefix = ""
            for (const part of rel.split(/[\\/]/)) {
              prefix = prefix ? join(prefix, part) : part
              const stat = lstatSync(resolve(ctx.location.directory, prefix), { throwIfNoEntry: false })
              if (!stat) break
              if (stat.isSymbolicLink()) throw new Error("Worker scope: symlink rejected")
              if (stat.isFile() && stat.nlink > 1) throw new Error("Worker scope: hardlinked file rejected")
            }
          }
        }
      }
    })
    await ctx.tool.hook("execute.after", async (event) => {
      if (!("sessionID" in event) || typeof event.sessionID !== "string") return
      if (routingSignals && workers.isParent(event.sessionID) && event.tool === "subagent"
          && event.status === "completed" && "result" in event) {
        const sessionID = (event.result as { metadata?: { sessionID?: unknown } })?.metadata?.sessionID
        if (typeof sessionID === "string") {
          workers.bind(event.sessionID, event.id, sessionID)
          await traceWorker("bound", sessionID)
        }
      }
      if (routingSignals) signals.observe(event)
      if (routingSignals && event.status === "error" && event.error?._tag === "Tool.Error"
          && event.error.error?._tag === "Permission.BlockedError"
          && (event.tool === "write" || event.tool === "edit")
          && (event.agent === "stack-developer" || event.agent === "stack-tester")) {
        const path = normalizedWritePath(event.input)
        if (path !== undefined) rememberDeniedWrite(event.sessionID, event.agent, path)
      }
      const session = event.sessionID
      if (event.status === "error") {
        consecutiveFailures.set(session, Math.min(2, (consecutiveFailures.get(session) ?? 0) + 1))
      } else {
        consecutiveFailures.delete(session)
      }
    })
    await ctx.session.hook("http.request", async (event) => {
      const url = new URL(event.request.url)
      if (routingSignals) {
        const readiness = signals.waitForExecution({
          sessionID: event.sessionID, kind: event.kind, model: event.model.id,
        })
        if (readiness !== undefined && !(await readiness)) return
        const metadata = signals.request({
          sessionID: event.sessionID, kind: event.kind, model: event.model.id, url: event.request.url,
        })
        if (metadata) {
          event.request.headers.set("x-local-session", metadata.session)
          event.request.headers.set("x-local-task", metadata.task)
          event.request.headers.set("x-local-kind", metadata.kind)
          if (metadata.outcome && metadata.outcomeID) {
            event.request.headers.set("x-local-outcome", metadata.outcome)
            event.request.headers.set("x-local-outcome-id", metadata.outcomeID)
          }
        }
      }
      if (url.origin !== "http://127.0.0.1:4411") return
      event.request.headers.set("x-local-session", event.sessionID)
      if (event.kind === "primary" && consecutiveFailures.get(event.sessionID) === 2) {
        event.request.headers.set("x-local-tool-failures", "2")
        consecutiveFailures.delete(event.sessionID)
      }
    }, { providerID: "local-gateway" })
    if (routingSignals) {
      await ctx.session.hook("http.request", (event) => {
        if (!event.response && ["work", "auto"].includes(event.model.id)) budgetFallback.remember(event.request)
      }, { providerID: "local-gateway" })
      await ctx.session.hook("http.response", async (event) => {
        signals.acknowledge(event.request, event.response)
        const replacement = await budgetFallback.retry(event.request, event.response)
        if (replacement) event.response = replacement
      }, { providerID: "local-gateway" })
    }
    await ctx.session.hook("compaction", (event) => {
      event.system.push({
        type: "text",
        text: "In OpenCode’s required checkpoint template, preserve the objective, acceptance criteria, decisions, exact test commands and outcomes, unresolved issues, next action, and path to any existing sprint note. Omit credentials, secret values, verbatim tool logs, and raw transcripts.",
      })
    }, { providerID: "local-gateway" })
    await ctx.session.hook("context", async (event) => {
      const path = sprintCheckpointPath(event.sessionID)
      if (!path) return
      let exists = true
      try {
        await access(path)
      } catch {
        exists = false
        try {
          await mkdir(dirname(path), { mode: 0o700, recursive: true })
        } catch {
          return
        }
      }
      const location = JSON.stringify(path)
      event.system.push({
        type: "text",
        text: exists
          ? `The local sprint handoff for this session is at ${location}. Consult it when resuming or when you need the objective, decisions, test results, or unresolved work. Keep milestone notes outside the marked native checkpoint block.`
          : `For substantial work, use ${location} for the sprint handoff unless the user designated another local path. Update it at meaningful milestones and before initiating DCP compression. Keep credentials and raw logs out of the note.`,
      })
    }, { providerID: "local-gateway" })

    const saveOnCompaction = async () => {
      for await (const event of ctx.event.subscribe({ types: ["session.compaction.ended"], signal: subscription.signal })) {
        if (event.data.model?.providerID !== "local-gateway" || !event.data.text) continue
        const path = sprintCheckpointPath(event.data.sessionID)
        if (!path) continue
        try {
          await saveSprintCheckpoint(path, event.data.text)
        } catch {
          console.warn("Could not save the local sprint handoff.")
        }
      }
    }
    void saveOnCompaction().catch(() => {
      if (!subscription.signal.aborted) console.warn("The sprint handoff subscription ended unexpectedly.")
    })
    return () => subscription.abort()
  },
})
