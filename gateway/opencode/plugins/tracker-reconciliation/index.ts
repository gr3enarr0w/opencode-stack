import { Plugin } from "@opencode/plugin"
import { execFile } from "node:child_process"
import { readFileSync, realpathSync, statSync } from "node:fs"
import { isAbsolute, relative, sep } from "node:path"
import { fileURLToPath } from "node:url"
import { mergeHint, summarize } from "./workflow.mjs"

type Preview = { result: string; audited?: unknown[]; observed_main_sha?: string; reconciliation?: unknown; inventory_detail?: unknown }
const script = fileURLToPath(new URL("../../../review_after_merge.py", import.meta.url))
const pollInterval = 60_000

export default Plugin.define({
  id: "tracker-reconciliation",
  async setup(ctx) {
    // Only the operator environment may authorize the repo, workspace and state.
    const { OPENCODE_TRACKER_REPO: repo, OPENCODE_TRACKER_PROJECT: project,
      OPENCODE_TRACKER_STATE_DIR: state, OPENCODE_TRACKER_RECONCILE: reconcile,
      OPENCODE_TRACKER_CLOSE_REPO: closeRepo } = process.env
    const apply = reconcile === "1"
    const allowClose = apply && !!repo && closeRepo?.toLowerCase() === repo.toLowerCase()
    if (!repo || !/^[a-z0-9_.-]+\/[a-z0-9_.-]+$/i.test(repo) || !project || !state ||
        !isAbsolute(project) || !isAbsolute(state)) return
    let approved: string
    let stateRoot: string
    try {
      approved = realpathSync(project)
      stateRoot = realpathSync(state)
      const rel = relative(approved, stateRoot)
      if (!rel || (rel !== ".." && !rel.startsWith("../") && !isAbsolute(rel))) return
    } catch { return }
    const signal = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    let tail: Promise<unknown> = Promise.resolve()
    let pollStarted = false
    const turns = new Map<string, Promise<Preview>>()
    const mergeEvents = new Set<string>()

    async function scoped(sessionID: string) {
      try {
        const { location } = await ctx.session.get({ sessionID })
        return realpathSync(location.directory) === approved
      } catch { return false }
    }

    function detailReport(value: Record<string, unknown>) {
      const audited = Array.isArray(value.audited) ? value.audited : []
      const latest = audited.length && typeof audited[audited.length - 1] === "object"
        ? audited[audited.length - 1] as { report?: unknown } : undefined
      const path = typeof value.inventory_report === "string" ? value.inventory_report : latest?.report
      if (typeof path !== "string" || !isAbsolute(path)) return undefined
      try {
        const resolved = realpathSync(path)
        if (!resolved.startsWith(stateRoot + sep)) return undefined
        const info = statSync(resolved)
        if (!info.isFile() || info.size > 4 * 1024 * 1024) return undefined
        const parsed = JSON.parse(readFileSync(resolved, "utf8"))
        if (!parsed || typeof parsed !== "object" || parsed.repo !== repo!.toLowerCase()) return undefined
        return parsed
      } catch { return undefined }
    }

    function run(mode: "before-work" | "catch-up", title?: string, previewOnly = false): Promise<Preview> {
      const args = ["-E", "-B", script, mode, "--repo", repo!, "--state-dir", state!]
      if (title) args.push(`--proposed-title=${title}`)
      if (apply) args.push(previewOnly ? "--preview-reconciliation" : "--reconcile")
      if (allowClose) args.push("--allow-close")
      // A timeout or unreadable stdout cannot rule out writes from an apply run.
      const failure: Preview = { result: "failed", ...(apply && !previewOnly && { reconciliation: { result: "failed" } }) }
      // Serialize this process's requests; the existing private lock handles other processes.
      const task = tail.then(() => new Promise<Preview>((resolve) => {
        if (signal.signal.aborted) return resolve(failure)
        execFile("python3", args, { cwd: approved, signal: signal.signal, timeout: 180_000,
          maxBuffer: 4 * 1024 * 1024 }, (error, stdout) => {
          try {
            const value = JSON.parse(stdout)
            if (value.repo === repo!.toLowerCase()) {
              if (!error && value.result === "ok" &&
                  (value.tracker_writes === false || (apply && !previewOnly && value.tracker_writes === true))) {
                const detail = detailReport(value)
                if (detail) value.inventory_detail = detail
                resolve(value)
                return
              }
            }
          } catch { /* Never forward arbitrary command output to the model. */ }
          resolve(failure)
        })
      }))
      tail = task.catch(() => {})
      return task.catch(() => failure)
    }

    function startPoll() {
      if (pollStarted) return
      pollStarted = true
      const schedule = () => {
        if (signal.signal.aborted) return
        timer = setTimeout(() => {
          void run("catch-up").then(result => {
            if (result.result !== "ok" || result.audited?.length ||
                (result.reconciliation as { result?: string } | undefined)?.result === "applied") turns.clear()
          }).finally(schedule)
        }, pollInterval)
        timer.unref()
      }
      schedule()
    }

    function refresh(sessionID: string, title?: string) {
      const result = run("before-work", title)
      turns.delete(sessionID)
      turns.set(sessionID, result)
      if (turns.size > 256) turns.delete(turns.keys().next().value!)
      return result
    }

    await ctx.session.hook("prompt", (event) => { turns.delete(event.sessionID) })
    await ctx.session.hook("context", async (event) => {
      if (!await scoped(event.sessionID)) {
        // Do not filter other projects; an unavailable declared project is not clearance.
        return
      }
      startPoll()
      const result = await (turns.get(event.sessionID) ?? refresh(event.sessionID))
      event.system.push({ type: "text", text: summarize(result) })
    })
    await ctx.tool.hook("execute.after", async (event) => {
      if (!("sessionID" in event) || typeof event.sessionID !== "string" || event.status !== "completed" ||
          !mergeHint(event.tool, event.input) || !await scoped(event.sessionID)) return
      const key = JSON.stringify([event.sessionID, event.id])
      if (mergeEvents.has(key)) return
      mergeEvents.add(key)
      if (mergeEvents.size > 256) mergeEvents.delete(mergeEvents.values().next().value!)
      // A tool completion is a wake-up hint, never merge or criterion evidence.
      await refresh(event.sessionID)
    })
    await ctx.tool.transform((tools) => {
      tools.add({
        name: "tracker_reconciliation_preview",
        description: "Read the local tracker reconciliation summary or refresh before-work catch-up with an optional exact proposed issue title. Never applies tracker changes.",
        options: { codemode: false },
        input: { type: "object", properties: {
          operation: { type: "string", description: "Use preview. Tracker writes are denied." },
          proposed_title: { type: "string" },
        }, required: ["operation"], additionalProperties: false },
        execute: async (args, { sessionID }) => {
          const { operation, proposed_title: title } = args as { operation: unknown; proposed_title?: unknown }
          if (operation !== "preview") return { content: "Tracker writes denied. This integration is read-only." }
          if (!await scoped(sessionID)) return { content: "Tracker preview unavailable outside the opted-in project." }
          if (title !== undefined && (typeof title !== "string" || title.length > 256 || /[\x00-\x1f\x7f]/.test(title))) {
            return { content: "Tracker preview refused: expected a single proposed title of at most 256 characters." }
          }
          startPoll()
          const result = await (apply ? run("before-work", title, true) :
            title ? refresh(sessionID, title) : turns.get(sessionID) ?? refresh(sessionID))
          return { content: summarize(result) }
        },
      })
    })
    return () => { signal.abort(); clearTimeout(timer) }
  },
})
