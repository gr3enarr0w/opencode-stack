import assert from "node:assert/strict"
import { cp, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { fileURLToPath, pathToFileURL } from "node:url"
import test from "node:test"

const plugins = fileURLToPath(new URL("./plugins", import.meta.url))

type TextPart = { type: "text"; text: string }
type ContextEvent = {
  sessionID: string
  agent: string
  model: { id: string }
  system: TextPart[]
  messages: Array<{ role: string; content: unknown }>
  tools: Record<string, unknown>
}

test("sprint handoff context keeps the shared system prefix stable", async () => {
  const root = await mkdtemp(join(tmpdir(), "opencode-prefix-"))
  const previous = process.env.XDG_STATE_HOME
  try {
    await cp(plugins, join(root, "plugins"), { recursive: true })
    await writeFile(join(root, "package.json"), JSON.stringify({ type: "module" }))
    const stub = join(root, "node_modules", "@opencode", "plugin")
    await mkdir(stub, { recursive: true })
    await writeFile(join(stub, "package.json"),
      JSON.stringify({ name: "@opencode/plugin", type: "module", exports: "./index.js" }))
    await writeFile(join(stub, "index.js"),
      "export const Plugin = { define: (definition) => definition }\n")

    const plugin = (await import(pathToFileURL(join(root, "plugins", "local-routing", "index.ts")).href)).default
    const contexts: Array<(event: ContextEvent) => unknown> = []
    const ctx = {
      options: {},
      location: { directory: join(root, "project") },
      session: {
        hook: async (name: string, handler: (event: ContextEvent) => unknown) => {
          if (name === "context") contexts.push(handler)
        },
      },
      tool: { hook: async () => {} },
      event: { subscribe: async function* () {} },
    }
    const dispose = await plugin.setup(ctx as never)
    try {
      assert.ok(contexts.length > 0, "local-routing must register a context hook")
      const applyContext = async (event: ContextEvent) => {
        for (const handler of contexts) await handler(event)
      }
      process.env.XDG_STATE_HOME = join(root, "state")
      const sessionID = "ses_FixturePrefix1"
      const handoff = join(root, "state", "opencode", "sprint-handoffs", `${sessionID}.md`)
      const event = (session = sessionID): ContextEvent => ({
        sessionID: session,
        agent: "build",
        model: { id: "auto" },
        system: [{ type: "text", text: "shared instructions" }],
        messages: [{ role: "user", content: "fixture prompt" }],
        tools: { read: {} },
      })

      const lastBlock = (context: ContextEvent) => context.system.at(-1)?.text ?? ""
      const realUser = { role: "user", content: "fixture prompt" }
      const assertRealUserOnly = (context: ContextEvent, label: string) => {
        assert.equal(context.messages.length, 1, `${label} must not add synthetic messages`)
        assert.equal(context.messages.at(-1)?.role, "user", `${label} must end with the real user`)
        assert.deepEqual(context.messages.at(-1), realUser, `${label} must not alter the real user`)
        assert.ok(!JSON.stringify(context.messages).includes("sprint handoff"),
          `${label} must not append synthetic user turns`)
      }

      const missing = event()
      await applyContext(missing)
      await mkdir(join(root, "state", "opencode", "sprint-handoffs"), { recursive: true })
      await writeFile(handoff, "# Sprint handoff\n")
      const resumed = event()
      await applyContext(resumed)
      assert.ok(JSON.stringify([missing, resumed]).includes(handoff),
        "the plugin must still provide the session handoff path")
      assert.deepEqual(missing.system.slice(0, -1), [{ type: "text", text: "shared instructions" }],
        "the session handoff must follow the shared system blocks")
      assert.ok(!JSON.stringify(missing.system.slice(0, -1)).includes(handoff),
        "the session path must appear only in the final system block")
      assert.deepEqual(resumed.system, missing.system,
        "creating or resuming a sprint note must not change the full system prompt")
      assertRealUserOnly(missing, "first turn")
      assertRealUserOnly(resumed, "resumed turn")

      const otherSessionID = "ses_FixturePrefix2"
      const otherHandoff = join(root, "state", "opencode", "sprint-handoffs", `${otherSessionID}.md`)
      const otherSession = event(otherSessionID)
      await applyContext(otherSession)
      assert.ok(lastBlock(otherSession).includes(otherHandoff),
        "each session must still receive its own handoff path")
      assert.deepEqual(otherSession.system.slice(0, -1), missing.system.slice(0, -1),
        "shared system blocks must match across sessions")
      assert.equal(lastBlock(otherSession).replace(otherHandoff, handoff), lastBlock(missing),
        "cross-session system prompts may differ only by the path in the final block")
      assertRealUserOnly(otherSession, "other session")
    } finally {
      dispose?.()
    }
  } finally {
    if (previous === undefined) delete process.env.XDG_STATE_HOME
    else process.env.XDG_STATE_HOME = previous
    await rm(root, { recursive: true, force: true })
  }
})
