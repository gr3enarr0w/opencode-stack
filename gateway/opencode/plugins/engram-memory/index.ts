import { Plugin } from "@opencode/plugin"
import { existsSync } from "node:fs"
import { spawn } from "node:child_process"
import { fileURLToPath } from "node:url"

const policy = fileURLToPath(new URL("./memory.py", import.meta.url))
const gatewayPython = fileURLToPath(new URL("../../../runtime/litellm-venv/bin/python", import.meta.url))
const python = process.env.OPENCODE_STACK_MEMORY_PYTHON ||
  (existsSync(gatewayPython) ? gatewayPython : "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3")
const categories = ["workflow", "testing", "communication", "review"]
const string = { type: "string" }
const reviewLabels: Record<string, string> = {
  approve: "Approve as written",
  reject: "Reject",
  keep: "Keep current rules",
  replace: "Replace the listed rules",
  narrow: "Save the narrower rule and keep the existing rules",
  defer: "Defer",
}
const output = (value: unknown) => ({ content: JSON.stringify(value) })

function local(payload: object, signal: AbortSignal): Promise<any> {
  return new Promise((resolve, reject) => {
    const child = spawn(python, ["-B", policy], {
      stdio: ["pipe", "pipe", "ignore"],
      env: { HOME: process.env.HOME, PATH: "/usr/bin:/bin" },
      signal,
    })
    let stdout = ""
    child.stdout.setEncoding("utf8").on("data", (chunk) => { stdout += chunk })
    child.stdin.on("error", () => {})
    child.on("error", reject)
    child.on("close", () => {
      try { resolve(JSON.parse(stdout)) }
      catch { reject(new Error("The local memory policy returned no result.")) }
    })
    child.stdin.end(JSON.stringify(payload))
  })
}

export default Plugin.define({
  id: "engram-memory",
  async setup(ctx) {
    async function decide(sessionID, signal, title: string, description: string, choices: string[], narrowLabel?: string) {
      const form = await ctx.session.form.create({
        sessionID, title,
        fields: [{
          key: "decision", type: "string", required: true, custom: false, title: "Decision",
          description,
          options: choices.map((value) => ({ value, label: value === "narrow" && narrowLabel ? narrowLabel : reviewLabels[value] })),
        }],
      })
      const ref = { sessionID, formID: form.id }
      try {
        const deadline = Date.now() + 180_000
        while (!signal.aborted && Date.now() < deadline) {
          const { state } = await ctx.session.form.get(ref)
          if (state.status === "answered") {
            const decision = state.answer.decision
            if (typeof decision === "string" && choices.includes(decision)) return { review: decision }
            return { action: "cancelled" }
          }
          if (state.status !== "pending") return { action: "cancelled" }
          await new Promise((resolve) => setTimeout(resolve, 600))
        }
        return { action: signal.aborted ? "cancelled" : "timed_out" }
      } finally {
        await ctx.session.form.cancel(ref).catch(() => {})
      }
    }

    await ctx.tool.transform((tools) => {
      tools.add({
        name: "local_memory_recall",
        description: "Recall selected local sprint evidence, durable facts, and approved workflow preferences for this workspace.",
        options: { codemode: false },
        input: { type: "object", properties: { query: string }, required: ["query"], additionalProperties: false },
        execute: async (args, context) => {
          const { query } = args as { query: string }
          const { location: { directory: root } } = await ctx.session.get({ sessionID: context.sessionID })
          const notes = await local({ operation: "recall", root, query }, context.signal)
          if (!Array.isArray(notes)) return output({ error: "Local memory recall failed." })
          // Keep policy evidence and source metadata out of the model's tool response.
          return output(notes.map(({ topic, kind, text, recorded, scope, status }) => ({
            topic, kind, text, recorded, scope, status,
          })))
        },
      })
      tools.add({
        name: "local_memory_consider",
        description: "Submit a concise milestone, sourced durable fact, or recurring workflow preference to local memory. The tool handles Strands screening and real user approval. Use the same stable topic when revising a fact or preference.",
        options: { codemode: false },
        input: {
          type: "object",
          properties: {
            kind: { type: "string", enum: ["checkpoint", "fact", "preference"] },
            category: { type: "string", enum: categories },
            topic: { type: "string", description: "Stable lowercase key, e.g. testing/unit-command" },
            text: { type: "string", description: "Concise note or proposed standing preference" },
            evidence: { type: "string", description: "Brief sanitized observations, test command/outcome, or why the preference is recurring" },
            source: { type: "string", description: "Project-relative source file for a fact, otherwise empty" },
            scope: { type: "string", enum: ["project", "global"], description: "Preference scope; defaults to project" },
            observation: { type: "boolean", description: "Count this preference observation across independent sessions before proposing it for approval" },
          },
          required: ["kind", "category", "topic", "text", "evidence", "source"],
          additionalProperties: false,
        },
        execute: async (args, context) => {
          const { sessionID, signal } = context
          const { location: { directory: root } } = await ctx.session.get({ sessionID })
          const { observation, ...submitted } = args as { observation?: boolean; kind: string; category: string; text: string; evidence: string }
          let candidate = submitted
          const prepared = await local({ operation: observation ? "observation" : "prepare", root, candidate, session: sessionID }, signal)
          if (prepared.candidate) candidate = prepared.candidate
          if (!prepared.plan || ["skip", "duplicate"].includes(prepared.plan.action)) {
            return output(prepared.plan ?? prepared)
          }
          const { plan, verdict } = prepared
          let review: string | null = null
          if (["replace", "review", "conflict"].includes(plan.action)) {
            const conflict = plan.action === "conflict"
            const replacing = plan.action === "replace"
            const related = (plan.related ?? []).map((r: { scope: string; text: string; relation: string }) => `${r.scope}: ${r.text} (${r.relation})`).join("\n")
            const description = (replacing ? "Current (" + (plan.scope ?? "project") + "): " + plan.old_text + "\n" : "") +
              (related ? "Related rules:\n" + related + "\n" : "") +
              "Proposed (" + (plan.scope ?? "project") + "): " + candidate.text + "\nEvidence: " + candidate.evidence
            const narrow = plan.narrow_scope ? "\nNarrowing saves the proposed exception at " + plan.narrow_scope + " scope." : ""
            const decision = await decide(sessionID, signal,
              conflict ? "Resolve related standing preferences?" :
                replacing ? "Replace a durable memory?" : "Save this standing preference?",
              description + narrow, plan.options ?? ["approve", "reject", "defer"],
              plan.scope === "global" && plan.narrow_scope === "project"
                ? "Save for this project only and keep the global rules" : undefined)
            if (decision.review === undefined) return output({ action: decision.action })
            review = decision.review
          }
          const result = await local({
            operation: "commit", root, candidate, session: sessionID, plan, verdict, review,
          }, signal)
          return output(result)
        },
      })
    })
    await ctx.session.hook("compaction", (event) => {
      event.system.push({ type: "text", text:
        "Preserve the last local memory checkpoint, unsaved milestone details, exact evidence, and open work. Save any unsaved milestone with local_memory_consider after resuming." })
    })
  },
})
