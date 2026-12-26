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
type ScopeFormState = { status: string; answer?: Record<string, unknown> }
type ScopeFormInput = {
  sessionID: string
  title: string
  fields: Array<{
    key: string
    type: string
    required: boolean
    custom: boolean
    title: string
    description: string
    options: Array<{ value: string; label: string }>
  }>
}
type ScopeBehavior = {
  state?: ScopeFormState
  createError?: boolean
  getError?: boolean
  agentPermissions?: Record<string, ScopeRule[]>
  failOfferLookup?: boolean
}
type InteractiveOptions = { stdin?: boolean; stdout?: boolean; argv?: string[] }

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

function overrideInteractive(options: InteractiveOptions = {}) {
  const stdin = Object.getOwnPropertyDescriptor(process, "stdin")
  const stdout = Object.getOwnPropertyDescriptor(process, "stdout")
  const previousArgv = process.argv
  Object.defineProperty(process, "stdin", {
    configurable: true, value: { isTTY: options.stdin ?? true },
  })
  Object.defineProperty(process, "stdout", {
    configurable: true, value: { isTTY: options.stdout ?? true },
  })
  process.argv = [...(options.argv ?? ["node", "opencode"])]
  return () => {
    if (stdin) Object.defineProperty(process, "stdin", stdin)
    if (stdout) Object.defineProperty(process, "stdout", stdout)
    process.argv = previousArgv
  }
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

function makeScopeHarness(root: string, options: Record<string, unknown>, behavior: ScopeBehavior = {}) {
  const contexts: Array<(event: ContextEvent) => unknown> = []
  const forms: ScopeFormInput[] = []
  const formRefs: Array<{ sessionID: string; formID: string }> = []
  const cancelled: Array<{ sessionID: string; formID: string }> = []
  const agentCalls: string[] = []
  let createAttempts = 0
  let getCalls = 0
  let formCount = 0
  let buildCalls = 0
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
        create: async (input: ScopeFormInput) => {
          createAttempts += 1
          if (behavior.createError) throw new Error("form create unavailable")
          formCount += 1
          forms.push(input)
          return { id: `form-${formCount}` }
        },
        get: async (ref: { sessionID: string; formID: string }) => {
          if (behavior.getError) throw new Error("form read unavailable")
          getCalls += 1
          formRefs.push(ref)
          return { state: behavior.state ?? { status: "answered", answer: { decision: "use" } } }
        },
        cancel: async (ref: { sessionID: string; formID: string }) => {
          cancelled.push(ref)
        },
      },
    },
    agent: {
      get: async ({ agentID }: { agentID: string }) => {
        agentCalls.push(agentID)
        if (agentID === "build") {
          buildCalls += 1
          if (behavior.failOfferLookup && buildCalls > 1) throw new Error("build permission lookup failed")
        }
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
    ctx, contexts, forms, formRefs, cancelled, agentCalls, applyContext, permissions,
    getCalls: () => getCalls,
    createAttempts: () => createAttempts,
  }
}

test("adaptive Auto delivery keeps coordinator guidance stable while scoping tools", async () => {
  const root = await mkdtemp(join(tmpdir(), "opencode-coordinator-"))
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
    const permissions = [{ action: "*", resource: "*", effect: "allow" }]
    const ctx = {
      options: { routingSignals: true },
      location: { directory: join(root, "project") },
      agent: { get: async () => ({ data: { permissions } }) },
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
      process.env.XDG_STATE_HOME = join(root, "state")
      const sessionID = "ses_FixtureCoordinator1"
      const taskID = "00000000-0000-4000-8000-000000000001"
      const event = (prompt: string): ContextEvent => ({
        sessionID,
        agent: "build",
        model: { id: "auto" },
        system: [{ type: "text", text: "shared instructions" }],
        messages: [{
          role: "user",
          content: [{ type: "text", text: prompt }],
          metadata: { localRoutingTask: taskID },
        }],
        tools: { read: {}, grep: {}, glob: {}, edit: {}, subagent: {}, shell: {} },
      })
      const applyContext = async (context: ContextEvent) => {
        for (const handler of contexts) await handler(context)
      }
      const ordinary = event("Fixture ordinary turn.")
      const testChange = event("Add a regression test for the coordinator.")
      const ordinaryOriginal = structuredClone(ordinary)
      const testChangeOriginal = structuredClone(testChange)
      await applyContext(ordinary)
      await applyContext(testChange)

      const shared = (context: ContextEvent) => context.system.slice(0, -1)
      const combined = (context: ContextEvent) =>
        shared(context).map((part) => part.text).join("\n")
      assert.ok(combined(ordinary).includes("Auto delivery"),
        "the adaptive Auto delivery block must remain active")
      assert.ok(combined(ordinary).includes("Read-only coordinator."),
        "coordinator guidance must stay in the shared system prefix")
      assert.ok(combined(ordinary).includes("Keep direct single edits for ordinary requests"),
        "ordinary editable requests must retain direct edit instructions")
      assert.ok(combined(ordinary).includes("read-only code-and-test assignments"),
        "coordinator-only requirements must be conditioned on read-only code-and-test assignments")
      assert.ok(combined(ordinary).includes(
        "for ordinary editable requests keep direct single edits and ignore these coordinator restrictions"),
        "ordinary editable requests must not be told to follow coordinator-only restrictions")
      assert.deepEqual(shared(testChange), shared(ordinary),
        "a test-changing turn must not change the shared system prefix")
      assert.ok(testChange.system.at(-1)?.text.includes(
        join(root, "state", "opencode", "sprint-handoffs", `${sessionID}.md`)),
        "the session handoff must stay in the final system block")
      assert.ok("edit" in ordinary.tools, "ordinary turns must keep their edit tool")
      assert.ok(!("edit" in testChange.tools),
        "a test-changing coordinator turn must retain the runtime edit restriction")
      assert.ok("subagent" in testChange.tools, "coordinator turns must keep subagent delegation")
      assert.deepEqual(ordinary.messages, ordinaryOriginal.messages,
        "ordinary scoping must not change the real user message")
      assert.deepEqual(testChange.messages, testChangeOriginal.messages,
        "coordinator scoping must not change the real user message")
    } finally {
      dispose?.()
    }
  } finally {
    if (previous === undefined) delete process.env.XDG_STATE_HOME
    else process.env.XDG_STATE_HOME = previous
    await rm(root, { recursive: true, force: true })
  }
})

test("ordinary interactive Auto offers configured scope through a supported form", async () => {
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
    }, async () => {
      const plugin = (await import(
        pathToFileURL(join(root, "plugins", "local-routing", "index.ts")).href
      )).default
      const withScenario = async <T>(
        options: Record<string, unknown>,
        behavior: ScopeBehavior,
        interactive: InteractiveOptions | null,
        fn: (harness: ReturnType<typeof makeScopeHarness>) => Promise<T>,
      ) => {
        const harness = makeScopeHarness(root, options, behavior)
        const dispose = await plugin.setup(harness.ctx as never)
        const restore = interactive ? overrideInteractive(interactive) : () => {}
        try {
          return await fn(harness)
        } finally {
          restore()
          dispose?.()
        }
      }
      const interactive = { stdin: true, stdout: true, argv: ["node", "opencode"] }

      await withScenario({ routingSignals: true }, {
        state: { status: "answered", answer: { decision: "use" } },
      }, interactive, async (harness) => {
        const event = contextEvent("ses_ScopeOfferUse1")
        await harness.applyContext(event)
        assert.equal(harness.forms.length, 1)
        const form = harness.forms[0]!
        assert.equal(form.sessionID, "ses_ScopeOfferUse1")
        assert.equal(form.title, "Auto scoped workflow and configured permissions")
        assert.equal(form.fields.length, 1)
        const field = form.fields[0]!
        assert.equal(field.key, "decision")
        assert.deepEqual(field.options, [
          { value: "use", label: "Use scoped Auto workflow" },
          { value: "keep-native", label: "Keep native behavior" },
        ])
        assert.match(field.description,
          /Auto scoped workflow offer for agent "build" with local-gateway\/auto/)
        assert.match(field.description,
          /- allow edit approved\.txt \(configured allow\)/)
        assert.match(field.description,
          /- deny edit denied\.txt \(configured deny \(not a runtime user denial\)\)/)
        assert.match(field.description,
          /- ask bash run-private-command \(configured ask; a user decision is required and may be denied at runtime\)/)
        assert.match(field.description, /pending or saved rules; not a complete effective list/)
        assert.match(field.description, /built-in defaults/)
        assert.match(field.description, /wildcard matching and rule precedence/)
        assert.match(field.description, /configuration merge order/)
        assert.match(field.description, /other agents' rules/)
        assert.match(field.description, /runtime user denials remain unknown and in force/)
        assert.match(field.description, /This offer does not grant, change, or widen permissions/)
        assert.deepEqual(harness.formRefs, [
          { sessionID: "ses_ScopeOfferUse1", formID: "form-1" },
        ])
        assert.deepEqual(harness.cancelled, [
          { sessionID: "ses_ScopeOfferUse1", formID: "form-1" },
        ])
        assert.ok(event.system.some((part) => part.text.startsWith("Auto delivery:")))
        assert.deepEqual(event.tools, { read: {}, edit: {}, write: {}, shell: {}, subagent: {} })
        assert.equal(harness.permissions.build.length, 3)
        assert.equal(harness.permissions.general.length, 3)

        const second = contextEvent("ses_ScopeOfferUse1")
        await harness.applyContext(second)
        assert.equal(harness.forms.length, 1, "a session must not be offered the form twice")
        assert.equal(harness.getCalls(), 1)
        assert.ok(second.system.some((part) => part.text.startsWith("Auto delivery:")))
      })

      await withScenario({ routingSignals: true }, {
        state: { status: "answered", answer: { decision: "keep-native" } },
      }, interactive, async (harness) => {
        const event = contextEvent("ses_ScopeOfferNative1")
        await harness.applyContext(event)
        assert.equal(harness.forms.length, 1)
        assert.ok(!event.system.some((part) => part.text.includes("Auto delivery")),
          "keep-native must leave ordinary Auto instructions out of the session")
        assert.deepEqual(event.tools, { read: {}, edit: {}, write: {}, shell: {}, subagent: {} })
        const second = contextEvent("ses_ScopeOfferNative1")
        await harness.applyContext(second)
        assert.equal(harness.forms.length, 1)
        assert.equal(harness.getCalls(), 1)
        assert.ok(!second.system.some((part) => part.text.includes("Auto delivery")))
      })

      for (const surface of [
        { stdin: false, stdout: true, argv: ["node", "opencode"] },
        { stdin: true, stdout: true, argv: ["node", "opencode", "run", "--standalone"] },
      ]) {
        await withScenario({ routingSignals: true }, {}, surface, async (harness) => {
          const event = contextEvent("ses_ScopeOfferHeadless1")
          await harness.applyContext(event)
          assert.equal(harness.forms.length, 0, "headless runs must not create forms")
          assert.equal(harness.getCalls(), 0, "headless runs must not poll forms")
          assert.equal(harness.cancelled.length, 0)
          assert.equal(harness.agentCalls.filter((id) => id === "build").length, 1)
          assert.ok(event.system.some((part) => part.text.startsWith("Auto delivery:")))
        })
      }

      await withScenario({ routingSignals: true, adaptiveDelivery: false }, {}, interactive,
        async (harness) => {
          const event = contextEvent("ses_ScopeOfferOptOut1")
          await harness.applyContext(event)
          assert.equal(harness.forms.length, 0)
          assert.equal(harness.getCalls(), 0)
          assert.equal(harness.agentCalls.length, 0)
          assert.ok(!event.system.some((part) => part.text.includes("Auto delivery")))
        })

      for (const [index, override] of [
        { agent: "plan" },
        { model: { id: "work" } },
      ].entries()) {
        await withScenario({ routingSignals: true }, {}, interactive, async (harness) => {
          const event = contextEvent(`ses_ScopeOfferExplicit${index}`, override)
          await harness.applyContext(event)
          assert.equal(harness.forms.length, 0)
          assert.equal(harness.getCalls(), 0)
          assert.equal(harness.agentCalls.length, 0)
          assert.ok(!event.system.some((part) => part.text.includes("Auto delivery")))
        })
      }

      for (const disabled of ["1", "sometimes"]) {
        await withScenario({ routingSignals: true }, {}, interactive, async (harness) => {
          const event = contextEvent(`ses_ScopeOfferUntrusted${disabled}`)
          await withEnv({ OPENCODE_DISABLE_PROJECT_CONFIG: disabled }, async () => {
            await harness.applyContext(event)
          })
          assert.equal(harness.forms.length, 0)
          assert.equal(harness.getCalls(), 0)
          assert.equal(harness.agentCalls.filter((id) => id === "build").length, 1)
          assert.ok(event.system.some((part) => part.text.startsWith("Auto delivery:")))
        })
      }

      await withScenario({ routingSignals: true }, {}, interactive, async (harness) => {
        const event = contextEvent("ses_ScopeOfferDeniedTool1", {
          tools: { read: {}, write: {}, shell: {}, subagent: {} },
        })
        await harness.applyContext(event)
        assert.equal(harness.forms.length, 0)
        assert.equal(harness.getCalls(), 0)
        assert.equal(harness.agentCalls.length, 0)
        assert.ok(event.system.some((part) =>
          part.text.includes("Auto delivery unavailable: delegation disabled (edit tool denied or unavailable)")))
        assert.ok(!event.system.some((part) => part.text.startsWith("Auto delivery:")))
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
      }, interactive, async (harness) => {
        const event = contextEvent("ses_ScopeOfferMismatch1")
        await harness.applyContext(event)
        assert.equal(harness.forms.length, 0)
        assert.equal(harness.getCalls(), 0)
        assert.equal(harness.agentCalls.length, 2)
        assert.ok(event.system.some((part) =>
          part.text.includes("Auto delivery unavailable: delegation disabled because native build and general permissions differ")))
        assert.ok(!event.system.some((part) => part.text.startsWith("Auto delivery:")))
      })

      await withScenario({ routingSignals: true }, { state: { status: "dismissed" } },
        interactive, async (harness) => {
          const event = contextEvent("ses_ScopeOfferDismissed1")
          await harness.applyContext(event)
          assert.equal(harness.forms.length, 1)
          assert.equal(harness.getCalls(), 1)
          assert.deepEqual(harness.cancelled, [
            { sessionID: "ses_ScopeOfferDismissed1", formID: "form-1" },
          ])
          assert.ok(event.system.some((part) => part.text.startsWith("Auto delivery:")))
          const second = contextEvent("ses_ScopeOfferDismissed1")
          await harness.applyContext(second)
          assert.equal(harness.forms.length, 1)
          assert.equal(harness.getCalls(), 1)
        })

      await withScenario({ routingSignals: true }, { createError: true }, interactive,
        async (harness) => {
          const event = contextEvent("ses_ScopeOfferCreateFail1")
          await harness.applyContext(event)
          assert.equal(harness.forms.length, 0)
          assert.equal(harness.getCalls(), 0)
          assert.equal(harness.cancelled.length, 0)
          assert.equal(harness.createAttempts(), 1)
          assert.equal(harness.agentCalls.filter((id) => id === "build").length, 2)
          assert.ok(event.system.some((part) => part.text.startsWith("Auto delivery:")))
          const second = contextEvent("ses_ScopeOfferCreateFail1")
          await harness.applyContext(second)
          assert.equal(harness.createAttempts(), 1,
            "an unavailable form must not be retried for the session")
        })

      await withScenario({ routingSignals: true }, { failOfferLookup: true }, interactive,
        async (harness) => {
          const event = contextEvent("ses_ScopeOfferUnknown1")
          await harness.applyContext(event)
          assert.equal(harness.forms.length, 1)
          assert.match(harness.forms[0]!.fields[0]!.description,
            /agent build: configured permission rules are unavailable/)
          assert.match(harness.forms[0]!.fields[0]!.description, /built-in defaults/)
          assert.ok(event.system.some((part) => part.text.startsWith("Auto delivery:")))
        })

      assert.deepEqual(await readdir(join(root, "project")), [],
        "the interactive offer must not create project files or change permissions")
    })
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})
