import assert from "node:assert/strict"
import { cp, mkdir, mkdtemp, readdir, readFile, rm, writeFile } from "node:fs/promises"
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

test("local routing keeps shell credentials private and the system prefix stable", async (t) => {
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
    const shellHooks: Array<(event: { env: Record<string, string | undefined> }) => unknown> = []
    const ctx = {
      options: {},
      location: { directory: join(root, "project") },
      session: {
        hook: async (name: string, handler: (event: ContextEvent) => unknown) => {
          if (name === "context") contexts.push(handler)
        },
      },
      shell: {
        hook: async (name: string, handler: typeof shellHooks[number]) => {
          if (name === "create.before") shellHooks.push(handler)
        },
      },
      tool: { hook: async () => {} },
      event: { subscribe: async function* () {} },
    }
    const dispose = await plugin.setup(ctx as never)
    try {
      await t.test("shell hook removes inherited credential values without modifying the server", async () => {
        const ambient = {
          OPENCODE_GATEWAY_KEY: "fixture-gateway",
          DATABASE_URL: "fixture-database",
          CI_API_TOKEN: "fixture-unrelated",
          OTHER_API_TOKEN: "fixture-overridden",
          XDG_SESSION_TYPE: "tty",
        }
        await withEnv(ambient, async () => {
          const event = { env: {
            ...ambient,
            OTHER_API_TOKEN: "fixture-explicit-shell-override",
            SHELL_PLUGIN_TOKEN: "fixture-explicit-shell-only",
          } }
          for (const handler of shellHooks) await handler(event)
          assert.deepEqual(event.env, {
            XDG_SESSION_TYPE: "tty",
            OTHER_API_TOKEN: "fixture-explicit-shell-override",
            SHELL_PLUGIN_TOKEN: "fixture-explicit-shell-only",
          })
          for (const [name, value] of Object.entries(ambient)) assert.equal(process.env[name], value)
        })
      })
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

      for (const [index, agent] of [
        "stack-orchestrator", "stack-auto", "stack-delivery",
        "stack-developer", "stack-reviewer", "stack-tester", "stack-verifier",
      ].entries()) {
        const scoped = event(`ses_ScopedPrefix${index}`)
        scoped.agent = agent
        await applyContext(scoped)
        assert.deepEqual(scoped.system, [{ type: "text", text: "shared instructions" }],
          `${agent} must not receive sprint handoff path guidance`)
        assert.ok(!JSON.stringify(scoped).includes("sprint-handoffs"),
          `${agent} must not receive the session handoff path`)
        assertRealUserOnly(scoped, agent)
      }

      const nativeOrchestratorSession = "ses_NativeOrchestrator1"
      const nativeOrchestratorHandoff = join(
        root, "state", "opencode", "sprint-handoffs", `${nativeOrchestratorSession}.md`)
      const nativeOrchestrator = event(nativeOrchestratorSession)
      nativeOrchestrator.agent = "orchestrator"
      await applyContext(nativeOrchestrator)
      assert.deepEqual(nativeOrchestrator.system.slice(0, -1), [{ type: "text", text: "shared instructions" }],
        "native orchestrator handoff guidance must stay in the final system block")
      assert.ok(lastBlock(nativeOrchestrator).includes(nativeOrchestratorHandoff),
        "native orchestrator must keep its session sprint handoff path")
      assertRealUserOnly(nativeOrchestrator, "native orchestrator")
    } finally {
      dispose?.()
    }
  } finally {
    if (previous === undefined) delete process.env.XDG_STATE_HOME
    else process.env.XDG_STATE_HOME = previous
    await rm(root, { recursive: true, force: true })
  }
})

test("local-skill-router keeps shared guidance before changing recommendations", async () => {
  const root = await mkdtemp(join(tmpdir(), "opencode-skill-prefix-"))
  const previousFetch = globalThis.fetch
  const previousClassifier = process.env.OPENCODE_SKILL_CLASSIFIER_URL
  try {
    const moduleRoot = join(root, "gateway", "opencode")
    await cp(plugins, join(moduleRoot, "plugins"), { recursive: true })
    const skills = join(moduleRoot, "upstream-skills")
    for (const [id, trigger] of [
      ["alpha", "database corruption inspection"],
      ["beta", "release packaging deployment"],
    ]) {
      await mkdir(join(skills, id), { recursive: true })
      await writeFile(join(skills, id, "SKILL.md"),
        `---\nname: ${id}\ndescription: ${trigger}\n---\n\n${id.toUpperCase()}_WORKFLOW\n`)
    }
    await writeFile(join(skills, "catalog.json"), JSON.stringify([
      { id: "alpha", triggers: ["database corruption inspection"] },
      { id: "beta", triggers: ["release packaging deployment"] },
    ]))
    await writeFile(join(root, "package.json"), JSON.stringify({ type: "module" }))
    const stub = join(root, "node_modules", "@opencode", "plugin")
    await mkdir(stub, { recursive: true })
    await writeFile(join(stub, "package.json"),
      JSON.stringify({ name: "@opencode/plugin", type: "module", exports: "./index.js" }))
    await writeFile(join(stub, "index.js"),
      "export const Plugin = { define: (definition) => definition }\n")

    process.env.OPENCODE_SKILL_CLASSIFIER_URL = "http://127.0.0.1:9/v1/systemone"
    globalThis.fetch = (async (_input, init) => {
      const body = JSON.parse(String(init?.body ?? "{}"))
      const answers = Object.fromEntries(Object.keys(body.questions ?? {})
        .map((key) => [key, { choice: "yes" }]))
      return { ok: true, json: async () => ({ answers }) }
    }) as unknown as typeof fetch

    const plugin = (await import(
      pathToFileURL(join(moduleRoot, "plugins", "local-skill-router", "index.ts")).href
    )).default
    const contexts: Array<(event: ContextEvent) => unknown> = []
    const ctx = {
      skill: {
        transform: async (handler: (editor: {
          get: (id: string) => undefined
          add: (skill: unknown) => void
          update: (id: string, update: (skill: unknown) => void) => void
        }) => void) => handler({ get: () => undefined, add: () => {}, update: () => {} }),
      },
      session: {
        hook: async (name: string, handler: (event: ContextEvent) => unknown) => {
          if (name === "context") contexts.push(handler)
        },
      },
    }
    const dispose = await plugin.setup(ctx as never)
    try {
      assert.ok(contexts.length > 0, "local-skill-router must register a context hook")
      const applyContext = async (event: ContextEvent) => {
        for (const handler of contexts) await handler(event)
      }
      const event = (sessionID: string, query: string): ContextEvent => ({
        sessionID,
        agent: "build",
        model: { id: "auto" },
        system: [{ type: "text", text: "shared instructions" }],
        messages: [{ role: "user", content: query }],
        tools: { read: {}, skill: {} },
      })
      const guidanceOf = (context: ContextEvent) => {
        const blocks = context.system.filter((part) =>
          part.text.includes("native skill tool") && part.text.includes("Respect permission denials"))
        assert.equal(blocks.length, 1, "invariant skill guidance must appear once")
        assert.ok(!/\balpha\b|\bbeta\b/.test(blocks[0].text),
          "invariant skill guidance must not contain changing skill IDs")
        return blocks[0]
      }

      const first = event("ses_SkillPrefix1", "Inspect database corruption inspection.")
      const second = event("ses_SkillPrefix1", "Perform release packaging deployment.")
      const none = event("ses_SkillPrefix1", "Complete an unrelated arithmetic request.")
      await applyContext(first)
      await applyContext(second)
      await applyContext(none)
      const guidance = guidanceOf(first)
      assert.equal(guidanceOf(second).text, guidance.text,
        "invariant skill guidance must not change with the current recommendations")
      assert.equal(guidanceOf(none).text, guidance.text,
        "invariant skill guidance must remain when no skill is recommended")
      assert.deepEqual(first.system.slice(0, -1), second.system.slice(0, -1),
        "changing recommendations must not alter the shared system blocks")
      assert.deepEqual(first.system.slice(0, -1), none.system,
        "a turn without recommendations must keep the same shared system blocks")
      assert.equal(first.system.at(-1)?.text, "Local skill selector recommendations: alpha.")
      assert.equal(second.system.at(-1)?.text, "Local skill selector recommendations: beta.")
      assert.equal(none.system.at(-1)?.text, guidance.text,
        "the invariant guidance is the final block when no recommendation is present")
      for (const context of [first, second, none]) {
        assert.equal(context.messages.length, 1, "the plugin must not add synthetic messages")
        assert.equal(context.messages[0]?.role, "user")
        assert.deepEqual(context.tools, { read: {}, skill: {} },
          "the plugin must not change tools or permissions")
      }
      assert.equal(first.messages[0]?.content, "Inspect database corruption inspection.")
      assert.equal(second.messages[0]?.content, "Perform release packaging deployment.")
      assert.equal(none.messages[0]?.content, "Complete an unrelated arithmetic request.")

      const withHandoff = event("ses_SkillPrefix2", "Complete an unrelated arithmetic request.")
      const handoff = { type: "text" as const, text: "The local sprint handoff for this session is at \"/tmp/handoff.md\"." }
      withHandoff.system.push(handoff)
      await applyContext(withHandoff)
      assert.deepEqual(withHandoff.system, [
        { type: "text", text: "shared instructions" },
        guidance,
        handoff,
      ], "shared skill guidance must precede the trailing session-specific system block")
    } finally {
      dispose?.()
    }
  } finally {
    globalThis.fetch = previousFetch
    if (previousClassifier === undefined) delete process.env.OPENCODE_SKILL_CLASSIFIER_URL
    else process.env.OPENCODE_SKILL_CLASSIFIER_URL = previousClassifier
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
  const toolBefore: Array<(event: Record<string, unknown>) => unknown> = []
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
    tool: {
      hook: async (name: string, handler: (event: Record<string, unknown>) => unknown) => {
        if (name === "execute.before") toolBefore.push(handler)
      },
    },
    event: { subscribe: async function* () {} },
  }
  const applyContext = async (event: ContextEvent) => {
    for (const handler of contexts) await handler(event)
  }
  const runToolBefore = async (event: Record<string, unknown>) => {
    for (const handler of toolBefore) await handler(event)
  }
  return {
    ctx, agentCalls, applyContext, runToolBefore, permissions,
    forms: () => ({
      create: formCreateCalls, get: formGetCalls, cancel: formCancelCalls,
    }),
  }
}

test("managed loopback honors native choice while other HTTP servers ignore it", async () => {
  const { nativeBehaviorSelected } = await import("./plugins/local-routing/scope-offer.ts")
  const env = {
    OPENCODE_STACK_INTERACTIVE_SCOPE: "standalone-native",
    OPENCODE_STACK_PRIVATE_SERVER_PORT: "45678",
    OPENCODE_PASSWORD: "a".repeat(32),
  }
  const argv = ["opencode", "serve", "--hostname", "127.0.0.1", "--port", "45678"]
  assert.equal(nativeBehaviorSelected({ argv, env }), true)
  assert.equal(nativeBehaviorSelected({
    argv, env: { ...env, OPENCODE_STACK_PRIVATE_SERVER_PORT: "45679" },
  }), false)
  assert.equal(nativeBehaviorSelected({
    argv: ["opencode", "serve", "--hostname", "0.0.0.0", "--port", "45678"], env,
  }), false)
  assert.equal(nativeBehaviorSelected({
    argv, env: { ...env, OPENCODE_PASSWORD: undefined },
  }), false)
})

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

      const producerConsumerPrompt = "Set the count in east.json to 7 and in west.json to 8. "
        + "Update total.json to reflect the sum of the resulting counts. "
        + "Keep the existing JSON schema. Change nothing else."
      await withScenario({ routingSignals: true }, {}, {}, async (harness) => {
        const ordinary = contextEvent("ses_ProducerOrdinary1", {
          messages: [{ role: "user", content: "Set east.json to 7 and west.json to 8." }],
        })
        await harness.applyContext(ordinary)
        assert.ok("edit" in ordinary.tools && "write" in ordinary.tools)

        const target = contextEvent("ses_ProducerConsumer1", {
          messages: [{
            role: "user", content: producerConsumerPrompt,
            metadata: { localRoutingTask: "task-producer-consumer" },
          }],
        })
        await harness.applyContext(target)
        assert.deepEqual(target.tools, { read: {}, subagent: {} })
        const guidance = target.system.find((part) =>
          part.text.includes("On read-only producer/consumer file assignments"))
        assert.ok(guidance, "producer/consumer guidance must be present")
        assert.ok(guidance.text.includes("OMIT Depends-on entirely"),
          "detected producer/consumer mode must require omitting Depends-on")
        assert.ok(guidance.text.includes("trusted graph binds all verified producer inputs automatically"))
        assert.ok(guidance.text.includes("NEVER copy producer session IDs"))
        assert.ok(guidance.text.includes("Never pass sessionID input for EDIT or REVIEW"))
        assert.ok(guidance.text.includes("add one Depends-on: <worker sessionID> line per verified prerequisite"),
          "code-and-test guidance must keep explicit Depends-on behavior")
        assert.ok(guidance.text.indexOf("On read-only producer/consumer file assignments")
          < guidance.text.indexOf("On read-only code-and-test assignments"),
          "producer/consumer guidance must precede code-and-test guidance")
        assert.deepEqual(target.system.slice(0, -1), ordinary.system.slice(0, -1),
          "task-specific delegation must not change the shared system prefix")

        const fileCountOnly = contextEvent("ses_ProducerFileCount1", {
          messages: [{ role: "user", content: "Update east.json, west.json, and total.json to 0." }],
        })
        await harness.applyContext(fileCountOnly)
        assert.ok("edit" in fileCountOnly.tools && "write" in fileCountOnly.tools)

        const noRead = contextEvent("ses_ProducerNoRead1", {
          tools: { edit: {}, write: {}, shell: {}, subagent: {} },
          messages: [{
            role: "user", content: producerConsumerPrompt,
            metadata: { localRoutingTask: "task-producer-no-read" },
          }],
        })
        await harness.applyContext(noRead)
        assert.ok("edit" in noRead.tools && !("read" in noRead.tools),
          "missing read access must fall back to direct delivery without widening permissions")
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
      const orchestratorRules: ScopeRule[] = [
        { action: "edit", resource: "approved.txt", effect: "allow" },
        { action: "edit", resource: "denied.txt", effect: "deny" },
        { action: "bash", resource: "run-private-command", effect: "ask" },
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

      const orchestratorPermissions = {
        build: orchestratorRules,
        general: orchestratorRules,
        orchestrator: orchestratorRules,
      }
      await withScenario({ routingSignals: true }, { agentPermissions: orchestratorPermissions }, {},
        async (harness) => {
          const event = contextEvent("ses_OrchestratorOrdinary1", {
            agent: "orchestrator",
            messages: [{ role: "user", content: "Change approved.txt from 1 to 2 directly." }],
          })
          await harness.applyContext(event)
          const guidance = event.system.filter((part) => part.text.startsWith("Auto delivery:"))
            .map((part) => part.text).join("\n")
          assert.ok(guidance.includes("Orchestrate the outcome"))
          assert.ok(guidance.includes("delegate implementation and testing by default"))
          assert.ok(guidance.includes("explicit direct authorized edits remain allowed"))
          assert.ok(guidance.includes("use one general worker and verify by direct read after completion"))
          assert.ok(guidance.includes("Apply the following scoped protocol ONLY when edit tools are unavailable and the assignment is coordinated. For ordinary edits never start REVIEW, wait for the worker, read the result yourself and report once."))
          assert.ok(!guidance.includes("Keep direct single edits for ordinary requests"))
          assert.ok(!guidance.includes("Read-only coordinator"))
          assert.ok(!guidance.includes("Never call edit, write, execute or shell yourself"))
          assert.deepEqual(event.tools, { read: {}, edit: {}, write: {}, shell: {}, subagent: {} },
            "ordinary orchestrator keeps authorized direct tools and delegation")
          assert.deepEqual(harness.agentCalls, ["orchestrator", "general"])
          assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 })
          const coordinated = contextEvent("ses_OrchestratorOrdinary1", {
            agent: "orchestrator",
            messages: [{
              role: "user", content: "Fix add and add a regression.",
              metadata: { localRoutingTask: "task-orchestrator-scoped" },
            }],
          })
          const shared = { description: "Start a worker" }
          coordinated.tools.subagent = shared
          await harness.applyContext(coordinated)
          const tool = coordinated.tools.subagent as { description: string }
          assert.match(tool.description, /Scoped delegation active/)
          assert.match(tool.description, /EDIT <path>/)
          assert.match(tool.description, /REVIEW <worker sessionID>/)
          assert.match(tool.description, /RESUME/)
          assert.equal(shared.description, "Start a worker")
          const call = (description: string, id: string) => harness.runToolBefore({
            sessionID: coordinated.sessionID, agent: "orchestrator", tool: "subagent", id,
            input: { agent: "general", description, prompt: "Fix add.ts" },
          })
          await assert.rejects(call("Fix add", "freeform"), /Worker scope/)
          await assert.rejects(call("EDIT ../outside.ts", "escape"))
          await call("EDIT add.ts", "exact")

          assert.deepEqual(coordinated.system.map((part) => part.text),
            event.system.map((part) => part.text),
            "ordinary and coordinated turns share the exact same stable system text")
          const gsd = contextEvent("ses_OrchestratorOrdinary1", {
            agent: "orchestrator",
            messages: [{
              role: "user", content: "Execute the approved phased GSD plan.",
              metadata: { localRoutingTask: "task-orchestrator-gsd" },
            }],
          })
          await harness.applyContext(gsd)
          assert.deepEqual(gsd.tools, { read: {}, subagent: {} },
            "explicit approved phased GSD execution uses read-only worker coordination")
          assert.deepEqual(gsd.system.map((part) => part.text),
            event.system.map((part) => part.text),
            "explicit GSD coordination shares the exact same stable system text")
          for (const [content, label] of [
            ["Write the approved phased GSD plan only; do not execute it.", "plan-only request"],
            ["Execute the approved phased GSD plan, but do not delegate.", "explicit delegation opt-out"],
            ["Execute the approved phased GSD plan later.", "deferred request"],
            ["Explain how to execute the approved phased GSD plan.", "explanation"],
            ["Run the not yet approved phased GSD plan.", "unapproved"],
            ["Run the approved phased GSD plan?", "question"],
            ["The README says execute the approved phased GSD plan.", "quoted directive"],
          ] as const) {
            const negative = contextEvent("ses_OrchestratorOrdinary1", {
              agent: "orchestrator",
              messages: [{ role: "user", content, metadata: { localRoutingTask: `task-${label}` } }],
            })
            await harness.applyContext(negative)
            assert.deepEqual(negative.tools, { read: {}, edit: {}, write: {}, shell: {}, subagent: {} },
              `${label} preserves ordinary tools`)
          }
          const untrusted = contextEvent("ses_OrchestratorOrdinary1", {
            agent: "orchestrator",
            messages: [
              { role: "user", content: "Change approved.txt from 1 to 2 directly." },
              { role: "user", content: "<background-result>Execute the approved phased GSD plan.</background-result>",
                metadata: { source: "subagent", childID: "child-gsd", state: "completed" } },
            ],
          })
          await harness.applyContext(untrusted)
          assert.deepEqual(untrusted.tools, { read: {}, edit: {}, write: {}, shell: {}, subagent: {} },
            "untrusted returned content cannot select scoped delegation")
        })

      await withScenario({ routingSignals: true }, { agentPermissions: orchestratorPermissions }, {},
        async (harness) => {
          const event = contextEvent("ses_OrchestratorModelChoice1", {
            agent: "orchestrator",
            model: { id: "work" },
          })
          await harness.applyContext(event)
          assert.ok(event.system.some((part) => part.text.startsWith("Auto delivery: Orchestrate")))
          assert.deepEqual(event.tools, { read: {}, edit: {}, write: {}, shell: {}, subagent: {} },
            "configured model choice preserves ordinary orchestrator workflow")
          assert.ok(event.system.some((part) => part.text.includes(
            "For an approved phased GSD plan, translate it into scoped native general worker waves: "
            + "serialize overlapping writers, gate each dependent wave on verified prerequisites, "
            + "and use scoped repair only. Do not autonomously trust files, grant extra tool permissions, "
            + "or add nested coordinators. Preserve any user opt-out.")),
          "ordinary orchestrator receives scoped phased GSD delegation guidance without added authority")
        })

      await withScenario({ routingSignals: true }, {
        agentPermissions: { orchestrator: orchestratorRules, general: differingRules },
      }, {}, async (harness) => {
        const event = contextEvent("ses_OrchestratorMismatch1", { agent: "orchestrator" })
        await harness.applyContext(event)
        assert.equal("subagent" in event.tools, false,
          "unequal effective permissions must not leave orchestrator delegation exposed")
        assert.ok("edit" in event.tools && "write" in event.tools && "shell" in event.tools)
        assert.ok(event.system.some((part) =>
          part.text.includes("effective orchestrator and general permissions differ (not equal)")))
        assert.ok(!event.system.some((part) => part.text.startsWith("Auto delivery: Orchestrate")))
        assert.deepEqual(harness.forms(), { create: 0, get: 0, cancel: 0 })
      })

      await withScenario({ routingSignals: true }, {
        agentPermissions: { orchestrator: orchestratorRules },
      }, {}, async (harness) => {
        const event = contextEvent("ses_OrchestratorUnavailable1", { agent: "orchestrator" })
        await harness.applyContext(event)
        assert.equal("subagent" in event.tools, false,
          "permission lookup failure must fail closed on orchestrator delegation")
        assert.ok(event.system.some((part) =>
          part.text.includes("comparison failed or was denied")))
        assert.ok(!event.system.some((part) => part.text.startsWith("Auto delivery: Orchestrate")))
      })

      await withScenario({ routingSignals: true }, { agentPermissions: orchestratorPermissions }, {},
        async (harness) => {
          const event = contextEvent("ses_OrchestratorDenied1", {
            agent: "orchestrator",
            tools: { read: {}, write: {}, shell: {}, subagent: {} },
          })
          await harness.applyContext(event)
          assert.equal("subagent" in event.tools, false,
            "a denied edit must not leave orchestrator delegation exposed")
          assert.ok("write" in event.tools && "shell" in event.tools)
          assert.ok(event.system.some((part) =>
            part.text.includes("delegation disabled (edit tool denied or unavailable)")))
          assert.ok(!event.system.some((part) => part.text.startsWith("Auto delivery: Orchestrate")))
        })

      await withScenario({ routingSignals: true }, { agentPermissions: orchestratorPermissions }, {},
        async (harness) => {
          const event = contextEvent("ses_OrchestratorScoped1", {
            agent: "orchestrator",
            messages: [{
              role: "user", content: "Fix add and add a regression.",
              metadata: { localRoutingTask: "task-orchestrator-scoped" },
            }],
          })
          await harness.applyContext(event)
          assert.deepEqual(event.tools, { read: {}, subagent: {} },
            "coordination turns retain the scoped delegation workflow")
          assert.ok(event.system.some((part) =>
            part.text.startsWith("Auto delivery: Orchestra")
            && part.text.includes("producer/consumer")
            && part.text.includes("Never pass sessionID input for EDIT or REVIEW")
            && !part.text.includes("Read-only coordinator")))
        })

      await withScenario({ routingSignals: true }, { agentPermissions: orchestratorPermissions }, {},
        async (harness) => {
          const guarded = {
            sessionID: "ses_OrchestratorGuard1",
            agent: "orchestrator",
            tool: "edit",
            id: "call_orchestrator_guard",
            input: { path: "approved.txt" },
          }
          await assert.rejects(() => harness.runToolBefore(guarded),
            /Worker scope missing after reload/)
          await harness.applyContext(contextEvent(guarded.sessionID, { agent: "orchestrator" }))
          await harness.runToolBefore(guarded)
        })

      assert.deepEqual(await readdir(join(root, "project")), [],
        "the interactive offer must not create project files or change permissions")
    })
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})

test("approved GSD requests expose and explain the dispatcher only to the orchestrator", async () => {
  const root = await mkdtemp(join(tmpdir(), "opencode-gsd-route-"))
  try {
    await cp(plugins, join(root, "plugins"), { recursive: true })
    await writeFile(join(root, "package.json"), JSON.stringify({ type: "module" }))
    const stub = join(root, "node_modules", "@opencode", "plugin")
    await mkdir(stub, { recursive: true })
    await writeFile(join(stub, "package.json"), JSON.stringify({ type: "module", exports: "./index.js" }))
    await writeFile(join(stub, "index.js"), "export const Plugin = { define: (definition) => definition }\n")
    const plugin = (await import(pathToFileURL(join(root, "plugins/local-routing/index.ts")).href)).default
    const contexts: Array<(event: ContextEvent) => unknown> = []
    const added: string[] = []
    const ctx = {
      options: { routingSignals: true, trustedAssignments: true, approvedPhasedPlan: {
        objective: "fixture", approved: ["src/a"], plan: { phases: [] },
      } },
      location: { directory: join(root, "project") },
      session: { hook: async (name: string, handler: (event: ContextEvent) => unknown) => {
        if (name === "context") contexts.push(handler)
      } },
      tool: { hook: async () => {}, transform: async (f: (tools: unknown) => void) =>
        f({ add: (tool: { name: string }) => added.push(tool.name) }) },
      event: { subscribe: async function* () {} },
    }
    const dispose = await plugin.setup(ctx as never)
    try {
      assert.ok(added.includes("execute_approved_phased_plan"))
      const run = async (agent: string, content: string, sessionID: string) => {
        const event: ContextEvent = { sessionID, agent, model: { id: "auto" }, system: [],
          messages: [{ role: "user", content }], tools: { read: {}, execute_approved_phased_plan: {} } }
        for (const handler of contexts) await handler(event)
        return event
      }
      const approved = await run("orchestrator", "Execute the approved phased GSD plan", "ses_GsdApproved")
      assert.ok("execute_approved_phased_plan" in approved.tools)
      assert.match(JSON.stringify(approved.system), /execute_approved_phased_plan/)
      for (const event of [
        await run("orchestrator", "Discuss the phased GSD plan", "ses_GsdDiscuss"),
        await run("stack-developer", "Execute the approved phased GSD plan", "ses_GsdWorker"),
      ]) {
        assert.ok(!("execute_approved_phased_plan" in event.tools))
        assert.doesNotMatch(JSON.stringify(event.system), /execute_approved_phased_plan/)
      }
    } finally { dispose?.() }
  } finally { await rm(root, { recursive: true, force: true }) }
})


test("approved GSD tool invokes dispatcher and preserves partial results on failure", async () => {
  const root = await mkdtemp(join(tmpdir(), "opencode-gsd-dispatch-"))
  try {
    await cp(plugins, join(root, "plugins"), { recursive: true })
    await mkdir(join(root, "project"))
    await writeFile(join(root, "package.json"), JSON.stringify({ type: "module" }))
    const stub = join(root, "node_modules", "@opencode", "plugin")
    await mkdir(stub, { recursive: true })
    await writeFile(join(stub, "package.json"), JSON.stringify({ type: "module", exports: "./index.js" }))
    await writeFile(join(stub, "index.js"), "export const Plugin = { define: (definition) => definition }\n")
    await writeFile(join(root, "dispatch.py"), `import json, sys
from pathlib import Path
def orchestrate_approved_plan(objective, approved, plan, *, project, gateway_alias=None, **recovery):
    import time
    time.sleep(0.2)
    Path(project, "received.json").write_text(json.dumps([objective, sorted(approved), plan, gateway_alias, recovery]))
    print(json.dumps({"type": "gsd_gate", "item": "alpha", "prompt": "verified"}), flush=True)
    verdict = sys.stdin.readline().strip()
    print("accepted: alpha; denied: beta; verdict: " + verdict, flush=True)
    print("dependent task blocked", file=sys.stderr, flush=True)
    return 1
`)
    await writeFile(join(root, "gsd_session.py"), `def recovery_options(project, value):
    return {"state_dir": value["stateDir"], "profile": value["profile"], "authorized": True}
def delivery_id(project, options, approved):
    return "fixture-delivery"
`)
    const plugin = (await import(pathToFileURL(join(root, "plugins/local-routing/index.ts")).href)).default
    const contexts: Array<(event: ContextEvent) => unknown> = []
    let execute: (args: object, context: object) => Promise<unknown> = async () => { throw Error("tool missing") }
    const ctx = {
      options: { routingSignals: true, trustedAssignments: true, approvedPhasedPlan: {
        objective: "fixture", approved: ["src/a"], plan: { phases: [] }, gatewayAlias: "local",
        recovery: { stateDir: join(root, "state"), profile: "work" } } },
      location: { directory: join(root, "project") },
      session: {
        hook: async (name: string, handler: (event: ContextEvent) => unknown) => { if (name === "context") contexts.push(handler) },
        form: { create: async () => ({ id: "form" }), get: async () => ({ state: { status: "answered", answer: { verdict: "accepted" } } }), cancel: async () => {} },
      },
      tool: { hook: async () => {}, transform: async (f: (tools: unknown) => void) => f({ add: (tool: { name: string; execute: typeof execute }) => { if (tool.name === "execute_approved_phased_plan") execute = tool.execute } }) },
      event: { subscribe: async function* () {} },
    }
    const dispose = await plugin.setup(ctx as never)
    try {
      const context = { sessionID: "ses_GsdDispatch", signal: new AbortController().signal }
      await assert.rejects(() => execute({}, context), /not authorized/)
      const event: ContextEvent = { sessionID: context.sessionID, agent: "orchestrator", model: { id: "auto" }, system: [],
        messages: [{ role: "user", content: "Execute the approved phased GSD plan" }], tools: { execute_approved_phased_plan: {} } }
      for (const handler of contexts) await handler(event)
      const first = execute({}, context)
      await assert.rejects(() => execute({}, context), /already running/)
      await assert.rejects(() => first, (error: Error) => {
        assert.match(error.message, /accepted: alpha; denied: beta; verdict: accepted/)
        assert.match(error.message, /dependent task blocked/)
        assert.match(error.message, /GSD recovery delivery: fixture-delivery/)
        return true
      })
      assert.deepEqual(JSON.parse(await readFile(join(root, "project", "received.json"), "utf8")),
        ["fixture", ["src/a"], { phases: [] }, "local", { state_dir: join(root, "state"), profile: "work", authorized: true }])
    } finally { dispose?.() }
  } finally { await rm(root, { recursive: true, force: true }) }
})

test("approved GSD tool executes real waves and repairs only the failed task", async () => {
  const root = await mkdtemp(join(tmpdir(), "opencode-gsd-real-"))
  const realDispatch = fileURLToPath(new URL("./dispatch.py", import.meta.url))
  try {
    await cp(plugins, join(root, "plugins"), { recursive: true })
    await mkdir(join(root, "project", "src"), { recursive: true })
    await writeFile(join(root, "project", "src", "input"), "fixture")
    await writeFile(join(root, "package.json"), JSON.stringify({ type: "module" }))
    const stub = join(root, "node_modules", "@opencode", "plugin")
    await mkdir(stub, { recursive: true })
    await writeFile(join(stub, "package.json"), JSON.stringify({ type: "module", exports: "./index.js" }))
    await writeFile(join(stub, "index.js"), "export const Plugin = { define: (definition) => definition }\n")
    await writeFile(join(root, "dispatch.py"), `import importlib.util, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(${JSON.stringify(realDispatch)}).parent))
spec = importlib.util.spec_from_file_location('fixture_real_dispatch', ${JSON.stringify(realDispatch)})
real = importlib.util.module_from_spec(spec)
spec.loader.exec_module(real)
sys.modules["dispatch"] = real
real._preflight = lambda alias: None
real._startup_preflight = lambda project: None
counts = {}
def deliver(project, item, alias, approved):
    with (project / 'calls').open('a') as f:
        f.write(item['id'] + (' repair' if item.get('repair_gaps') else '') + '\\n')
    return 'delivered'
def verify(project, item, criteria, alias):
    counts[item['id']] = counts.get(item['id'], 0) + 1
    status = 'failed' if item['id'] == 'beta' and counts[item['id']] == 1 else 'passed'
    return json.dumps({'checks': [{'index': i, 'status': status, 'observation': 'fixture observation'} for i in range(len(criteria))]})
real._deliver = deliver
real._verify = verify
orchestrate_approved_plan = real.orchestrate_approved_plan
`)
    const task = (id: string, reads: string[], writes: string[], depends_on: string[] = []) => ({
      id, objective: `complete ${id}`, requirements: ["R"], reads, writes, depends_on, checks: [`verify ${id}`],
    })
    const plan = { requirements: [{ id: "R", text: "produce and review fixture outputs" }], phases: [
      { id: "one", tasks: [task("alpha", ["src/input"], ["src/alpha"]), task("beta", ["src/input"], ["src/beta"])] },
      { id: "two", tasks: [task("join", ["src/alpha", "src/beta"], [], ["alpha", "beta"])] },
    ] }
    const plugin = (await import(pathToFileURL(join(root, "plugins/local-routing/index.ts")).href)).default
    const contexts: Array<(event: ContextEvent) => unknown> = []
    let execute: (args: object, context: object) => Promise<unknown> = async () => { throw Error("tool missing") }
    const verdicts: string[] = []
    const ctx = {
      options: { routingSignals: true, trustedAssignments: true, approvedPhasedPlan: {
        objective: "fixture", approved: ["src/input", "src/alpha", "src/beta"], plan, gatewayAlias: "local" } },
      location: { directory: join(root, "project") },
      session: {
        hook: async (name: string, handler: (event: ContextEvent) => unknown) => { if (name === "context") contexts.push(handler) },
        form: { create: async ({ title }: { title: string }) => { verdicts.push(title); return { id: "form" } }, get: async () => ({ state: { status: "answered", answer: { verdict: "accepted" } } }), cancel: async () => {} },
      },
      tool: { hook: async () => {}, transform: async (f: (tools: unknown) => void) => f({ add: (tool: { name: string; execute: typeof execute }) => { if (tool.name === "execute_approved_phased_plan") execute = tool.execute } }) },
      event: { subscribe: async function* () {} },
    }
    const dispose = await plugin.setup(ctx as never)
    try {
      const context = { sessionID: "ses_RealGsd", signal: new AbortController().signal }
      const event: ContextEvent = { sessionID: context.sessionID, agent: "orchestrator", model: { id: "auto" }, system: [], messages: [{ role: "user", content: "Execute the approved phased GSD plan" }], tools: { execute_approved_phased_plan: {} } }
      for (const handler of contexts) await handler(event)
      const result = await execute({}, context)
      assert.match(JSON.stringify(result), /accepted: alpha, beta, join/)
      const calls = (await readFile(join(root, "project", "calls"), "utf8")).trim().split("\n")
      assert.equal(calls.filter((call) => call === "alpha").length, 1)
      assert.equal(calls.filter((call) => call === "beta").length, 1)
      assert.equal(calls.filter((call) => call === "beta repair").length, 1)
      assert.equal(calls.at(-1), "join")
      assert.equal(verdicts.length, 3)
      for (const handler of contexts) await handler(event)
      await assert.rejects(() => execute({}, context), /not authorized/)
      assert.deepEqual((await readFile(join(root, "project", "calls"), "utf8")).trim().split("\n"), calls)
    } finally { dispose?.() }
  } finally { await rm(root, { recursive: true, force: true }) }
})
