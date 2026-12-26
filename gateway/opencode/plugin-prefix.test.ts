import assert from "node:assert/strict"
import { cp, mkdir, mkdtemp, readdir, rm, writeFile } from "node:fs/promises"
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
  messages: Array<{ role: string; content: unknown; metadata?: Record<string, unknown> }>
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

type ScopeRule = { action: string; resource: string; effect: string }
type ScopeBehavior = {
  agentPermissions?: Record<string, ScopeRule[]>
}

function contextEvent(sessionID: string, overrides: Partial<ContextEvent> = {}): ContextEvent {
  return {
    sessionID,
    agent: "build",
    model: { id: "auto" },
    system: [{ type: "text", text: "shared instructions" }],
    messages: [{ role: "user", content: "fixture prompt" }],
    tools: { read: {}, edit: {}, write: {}, shell: {}, subagent: {} },
    ...overrides,
  }
}

function overrideArgv(argv: string[]) {
  const previous = process.argv
  process.argv = argv
  return () => { process.argv = previous }
}

async function withEnv<T>(updates: Record<string, string | undefined>, fn: () => Promise<T>) {
  const previous = new Map<string, string | undefined>()
  for (const [key, value] of Object.entries(updates)) {
    previous.set(key, process.env[key])
    if (value === undefined) delete process.env[key]
    else process.env[key] = value
  }
  try {
    return await fn()
  } finally {
    for (const [key, value] of previous) {
      if (value === undefined) delete process.env[key]
      else process.env[key] = value
    }
  }
}

function makeHarness(root: string, options: Record<string, unknown>, behavior: ScopeBehavior = {}) {
  const contexts: Array<(event: ContextEvent) => unknown> = []
  const agentCalls: string[] = []
  let formCreateCalls = 0
  let formGetCalls = 0
  let formCancelCalls = 0
  const defaultRules: ScopeRule[] = [
    { action: "edit", resource: "approved.txt", effect: "allow" },
    { action: "edit", resource: "denied.txt", effect: "deny" },
    { action: "bash", resource: "run-private-command", effect: "ask" },
  ]
  const permissions = behavior.agentPermissions ?? { build: defaultRules, general: defaultRules }
  const ctx = {
    options,
    location: { directory: join(root, "project") },
    session: {
      hook: async (name: string, handler: (event: ContextEvent) => unknown) => {
        if (name === "context") contexts.push(handler)
      },
      form: {
        create: async () => {
          formCreateCalls += 1
          return { id: "form-1" }
        },
        get: async () => {
          formGetCalls += 1
          return { state: { status: "answered", answer: { decision: "use" } } }
        },
        cancel: async () => {
          formCancelCalls += 1
        },
      },
    },
    agent: {
      get: async ({ agentID }: { agentID: string }) => {
        agentCalls.push(agentID)
        const rules = permissions[agentID]
        if (!rules) throw new Error(`agent ${agentID} unavailable`)
        return { data: { permissions: rules } }
      },
    },
    tool: { hook: async () => {} },
    event: { subscribe: async function* () {} },
  }
  const applyContext = async (event: ContextEvent) => {
    for (const handler of contexts) await handler(event)
  }
  return {
    ctx, agentCalls, applyContext, permissions,
    forms: () => ({
      create: formCreateCalls, get: formGetCalls, cancel: formCancelCalls,
    }),
  }
}

test("ordinary interactive Auto offers no form and keeps prior scoped behavior", async () => {
  const root = await mkdtemp(join(tmpdir(), "opencode-scope-offer-"))
  try {
    await cp(plugins, join(root, "plugins"), { recursive: true })
    await mkdir(join(root, "project"), { recursive: true })
    await mkdir(join(root, "state"), { recursive: true })
    await writeFile(join(root, "package.json"), JSON.stringify({ type: "module" }))
    const stub = join(root, "node_modules", "@opencode", "plugin")
    await mkdir(stub, { recursive: true })
    await writeFile(join(stub, "package.json"),
      JSON.stringify({ name: "@opencode/plugin", type: "module", exports: "./index.js" }))
    await writeFile(join(stub, "index.js"),
      "export const Plugin = { define: (definition) => definition }\n")

    await withEnv({
      XDG_STATE_HOME: join(root, "state"),
      OPENCODE_DISABLE_PROJECT_CONFIG: undefined,
      OPENCODE_STACK_INTERACTIVE_SCOPE: undefined,
    }, async () => {
      const plugin = (await import(
        pathToFileURL(join(root, "plugins", "local-routing", "index.ts")).href
      )).default
      const withScenario = async <T>(
        options: Record<string, unknown>,
        behavior: ScopeBehavior,
        scenario: { stdout?: boolean; argv?: string[] },
        fn: (harness: ReturnType<typeof makeHarness>) => Promise<T>,
      ) => {
        const harness = makeHarness(root, options, behavior)
        const restoreArgv = overrideArgv(scenario.argv ?? ["node", "opencode", "serve", "--stdio"])
        const dispose = await plugin.setup(harness.ctx as never)
        try {
          return await fn(harness)
        } finally {
          restoreArgv()
          dispose?.()
        }
      }

      await withScenario({ routingSignals: true }, {}, {}, async (harness) => {
        const event = contextEvent("ses_ScopeOfferDefault1")
        await harness.applyContext(event)
        assert.ok(event.system.some((part) => part.text.startsWith("Auto delivery:")))
        assert.deepEqual(event.tools, { read: {}, edit: {}, write: {}, shell: {}, subagent: {} })
        assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 },
          "the plugin must not create or poll a form")
        assert.deepEqual(harness.permissions.build, harness.permissions.general)
        const second = contextEvent("ses_ScopeOfferDefault1")
        await harness.applyContext(second)
        assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 })
        assert.ok(second.system.some((part) => part.text.startsWith("Auto delivery:")))
      })

      const markerScenarios: Array<{
        name: string; marker: string | undefined; offers: boolean; argv?: string[]
      }> = [
        { name: "verified standalone marker keeps scoped workflow", marker: "standalone", offers: true },
        { name: "native choice in standalone stdio process", marker: "standalone-native", offers: false },
        { name: "service process with native marker", marker: "standalone-native", offers: true,
          argv: ["node", "opencode", "serve", "--service"] },
        { name: "standalone stdio without marker", marker: undefined, offers: true },
        { name: "standalone service without stdio", marker: "standalone-native", offers: true,
          argv: ["node", "opencode", "serve"] },
        { name: "headless run with native marker", marker: "standalone-native", offers: true,
          argv: ["node", "opencode", "run", "--standalone"] },
        { name: "unknown marker value", marker: "1", offers: true },
        { name: "flag order before standalone serve", marker: "standalone-native", offers: false,
          argv: ["node", "opencode", "--standalone", "serve", "--stdio"] },
      ]
      for (const [index, scenario] of markerScenarios.entries()) {
        await withEnv({ OPENCODE_STACK_INTERACTIVE_SCOPE: scenario.marker }, async () => {
          await withScenario({ routingSignals: true }, {}, {
            argv: scenario.argv ? [...scenario.argv] : undefined,
          }, async (harness) => {
            const event = contextEvent(`ses_ScopeOfferMarker${index}`)
            await harness.applyContext(event)
            const hasAuto = event.system.some((part) => part.text.startsWith("Auto delivery:"))
            assert.equal(hasAuto, scenario.offers, scenario.name)
            assert.deepEqual(event.tools, { read: {}, edit: {}, write: {}, shell: {}, subagent: {} },
              `${scenario.name} must not grant or remove tools`)
            assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 }, scenario.name)
          })
        })
      }

      await withScenario({ routingSignals: true, adaptiveDelivery: false }, {}, {},
        async (harness) => {
          const event = contextEvent("ses_ScopeOfferOptOut1")
          await harness.applyContext(event)
          assert.ok(!event.system.some((part) => part.text.includes("Auto delivery")))
          assert.equal(harness.agentCalls.length, 0)
          assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 })
        })

      for (const [index, override] of [
        { agent: "plan" },
        { model: { id: "work" } },
      ].entries()) {
        await withScenario({ routingSignals: true }, {}, {}, async (harness) => {
          const event = contextEvent(`ses_ScopeOfferExplicit${index}`, override)
          await harness.applyContext(event)
          assert.ok(!event.system.some((part) => part.text.includes("Auto delivery")))
          assert.equal(harness.agentCalls.length, 0)
          assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 })
        })
      }

      for (const disabled of ["1", "sometimes"]) {
        await withScenario({ routingSignals: true }, {}, {}, async (harness) => {
          const event = contextEvent(`ses_ScopeOfferUntrusted${disabled}`)
          await withEnv({ OPENCODE_DISABLE_PROJECT_CONFIG: disabled }, async () => {
            await harness.applyContext(event)
          })
          assert.ok(event.system.some((part) => part.text.startsWith("Auto delivery:")))
          assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 })
        })
      }

      await withScenario({ routingSignals: true }, {}, {}, async (harness) => {
        const event = contextEvent("ses_ScopeOfferDeniedTool1", {
          tools: { read: {}, write: {}, shell: {}, subagent: {} },
        })
        await harness.applyContext(event)
        assert.ok(event.system.some((part) =>
          part.text.includes("Auto delivery unavailable: delegation disabled (edit tool denied or unavailable)")))
        assert.ok(!event.system.some((part) => part.text.startsWith("Auto delivery:")))
        assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 })
      })

      const differingRules: ScopeRule[] = [
        { action: "edit", resource: "approved.txt", effect: "allow" },
        { action: "edit", resource: "denied.txt", effect: "deny" },
      ]
      await withScenario({ routingSignals: true }, {
        agentPermissions: {
          build: [
            { action: "edit", resource: "approved.txt", effect: "allow" },
            { action: "edit", resource: "denied.txt", effect: "deny" },
            { action: "bash", resource: "run-private-command", effect: "ask" },
          ],
          general: differingRules,
        },
      }, {}, async (harness) => {
        const event = contextEvent("ses_ScopeOfferMismatch1")
        await harness.applyContext(event)
        assert.equal(harness.agentCalls.length, 2)
        assert.ok(event.system.some((part) =>
          part.text.includes("Auto delivery unavailable: delegation disabled because native build and general permissions differ")))
        assert.ok(!event.system.some((part) => part.text.startsWith("Auto delivery:")))
        assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 })
      })

      await withScenario({ routingSignals: true }, {}, {
        argv: ["node", "opencode", "serve", "--stdio"],
      }, async (harness) => {
        const event = contextEvent("ses_ScopeOfferNativeExplicit1", { agent: "plan" })
        await harness.applyContext(event)
        assert.equal(harness.agentCalls.length, 0)
        assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 })
      })

      assert.deepEqual(await readdir(join(root, "project")), [],
        "the interactive offer must not create project files or change permissions")
    })
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})
