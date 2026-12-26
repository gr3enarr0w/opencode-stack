import { Plugin } from "@opencode/plugin"
import { readFileSync } from "node:fs"
import { fileURLToPath } from "node:url"
import { buildIndex, candidates, selectWithStatus } from "./selector.mjs"

const root = fileURLToPath(new URL("../../upstream-skills/", import.meta.url))
const credentials = /\b(?:proxy-)?authorization\s*:\s*(?:bearer|basic)\s+\S+|-----BEGIN [^-]+PRIVATE KEY-----|(?:bearer|api[_ -]?key|access[_ -]?token|password|secret)\s*[:=]\s*\S{8,}|\b(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|AKIA)[a-zA-Z0-9_-]{12,}/i
interface MessageText { role?: string; content?: string | Array<{ type?: string; text?: string }> }

export default Plugin.define({
  id: "local-skill-router",
  async setup(ctx) {
    const entries = JSON.parse(readFileSync(root + "catalog.json", "utf8"))
    const catalog = buildIndex(root, entries)
    let index: typeof catalog = []
    const cache = new Map<string, { query: string; decision: Promise<{ skills: string[]; available: boolean }> }>()
    // Keep bodies out of the system inventory while preserving native skill permissions.
    await ctx.skill.transform((editor) => {
      cache.clear()
      index = catalog.filter(entry => {
        const existing = editor.get(entry.id)
        return !existing || existing.path === entry.path
      })
      for (const entry of index) {
        if (!editor.get(entry.id)) {
          editor.add({ id: entry.id, name: entry.id, path: entry.path, content: entry.body, autoinvoke: false })
        } else if (editor.get(entry.id)?.path === entry.path) {
          editor.update(entry.id, skill => { skill.autoinvoke = false })
        }
      }
    })
    await ctx.session.hook("context", async (event) => {
      // Keep invariant guidance in the shared prefix; put changing IDs in the final block.
      const guidance = {
        type: "text" as const,
        text: "When skill recommendations follow, load each exact ID using the native skill tool before following its workflow, unless already loaded or the task now has different requirements. Respect permission denials and explicit user choices.",
      }
      const handoff = event.system.findIndex((part) =>
        part.text.startsWith("The local sprint handoff for this session is at "))
      if (handoff === -1) event.system.push(guidance)
      else event.system.splice(handoff, 0, guidance)
      const user = (event.messages as MessageText[]).findLast(message => message.role === "user")
      const content = user?.content
      const text = typeof content === "string" ? content : (content ?? []).filter(part => part.type === "text").map(part => part.text ?? "").join("\n")
      const query = text.trim().slice(0, 1500)
      // An explicit mention takes precedence over automatic recommendations.
      if (!query || credentials.test(text) || /(?:^|\s)@[a-z][a-z0-9-]+/.test(query)) return
      let current = cache.get(event.sessionID)
      if (!current || current.query !== query) {
        if (cache.size >= 128 && !current) { const oldest = cache.keys().next(); if (!oldest.done) cache.delete(oldest.value) }
        current = { query, decision: selectWithStatus(query, candidates(index, query), process.env.OPENCODE_SKILL_CLASSIFIER_URL || "http://127.0.0.1:11434/v1/systemone") }
        cache.set(event.sessionID, current)
      }
      const decision = await current.decision
      // Retry unavailable classifier calls on the next turn instead of caching an empty decision.
      if (!decision.available && cache.get(event.sessionID) === current) cache.delete(event.sessionID)
      const skills = decision.skills
      if (skills.length) event.system.push({ type: "text", text: "Local skill selector recommendations: " + skills.join(", ") + "." })
    })
  },
})
