import assert from "node:assert/strict"
import { cp, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { fileURLToPath, pathToFileURL } from "node:url"
import test from "node:test"

const plugins = fileURLToPath(new URL("./plugins", import.meta.url))

type Hook = (event: Record<string, any>) => unknown

test("typed actor roles attribute children on first request and parents only after handoff", async () => {
  const root = await mkdtemp(join(tmpdir(), "opencode-attribution-"))
  const previousState = process.env.XDG_STATE_HOME
  process.env.XDG_STATE_HOME = join(root, "state")
  try {
    await cp(plugins, join(root, "plugins"), { recursive: true })
    await writeFile(join(root, "package.json"), JSON.stringify({ type: "module" }))
    const stub = join(root, "node_modules", "@opencode", "plugin")
    await mkdir(stub, { recursive: true })
    await writeFile(join(stub, "package.json"),
      JSON.stringify({ name: "@opencode/plugin", type: "module", exports: "./index.js" }))
    await writeFile(join(stub, "index.js"),
      "export const Plugin = { define: (definition) => definition }\n")
    await mkdir(join(root, "project"), { recursive: true })

    const plugin = (await import(pathToFileURL(join(root, "plugins", "local-routing", "index.ts")).href)).default
    const sessionHooks = new Map<string, Hook[]>()
    const toolHooks = new Map<string, Hook[]>()
    let finishEvents: (() => void) | undefined
    const eventsDone = new Promise<void>((resolve) => { finishEvents = resolve })
    let rolePermissions: Record<string, Array<Record<string, string>>> = {
      "stack-developer": [{ action: "edit", resource: "src/calc.py", effect: "allow" }],
      "stack-tester": [{ action: "edit", resource: "tests/test_calc.py", effect: "allow" }],
      "stack-reviewer": [],
    }
    const ctx = {
      options: { routingSignals: true },
      location: { directory: join(root, "project") },
      session: {
        hook: async (name: string, handler: Hook) => {
          const handlers = sessionHooks.get(name) ?? []
          handlers.push(handler)
          sessionHooks.set(name, handlers)
        },
      },
      tool: {
        hook: async (name: string, handler: Hook) => {
          const handlers = toolHooks.get(name) ?? []
          handlers.push(handler)
          toolHooks.set(name, handlers)
        },
      },
      event: {
        subscribe: async function* () {
          await eventsDone
        },
      },
      agent: {
        get: async ({ agentID }: { agentID: string }) => ({
          data: {
            permissions: rolePermissions[agentID] ?? [],
          },
        }),
      },
    }
    const dispose = await plugin.setup(ctx as never)
    try {
      const run = async (hooks: Map<string, Hook[]>, name: string, event: Record<string, any>) => {
        for (const handler of hooks.get(name) ?? []) await handler(event)
      }
      const beginTurn = async (sessionID: string, agent: string, text: string, messageID: string) => {
        const prompt = { sessionID, agent, metadata: {} as Record<string, unknown>, messageID }
        await run(sessionHooks, "prompt", prompt)
        const context = {
          sessionID,
          agent,
          model: { id: "auto" },
          system: [] as Array<{ type: "text"; text: string }>,
          messages: [{ role: "user", content: text, metadata: prompt.metadata }],
          tools: { read: {}, write: {}, edit: {}, subagent: {} },
        }
        await run(sessionHooks, "context", context)
        return context
      }
      const request = async (sessionID: string, kind = "primary") => {
        const event = {
          sessionID,
          kind,
          model: { id: "auto" },
          request: new Request("http://127.0.0.1:4412/v1/chat/completions", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: "{}",
          }),
        }
        await run(sessionHooks, "http.request", event)
        const path = join(root, "state", "opencode", "routing", "dispatches.jsonl")
        const rows = (await readFile(path, "utf8")).trim().split("\n").filter(Boolean)
          .map((line) => JSON.parse(line) as Record<string, unknown>)
        const receipt = rows.at(-1)!
        return {
          role: event.request.headers.get("x-local-responsibility"),
          receipt,
        }
      }
      const expectRole = async (sessionID: string, expected: string, label: string, kind = "primary") => {
        const result = await request(sessionID, kind)
        assert.equal(result.role, expected, label)
        assert.equal(result.receipt.responsibility, expected, label)
        return result
      }

      const typedInput = (role: string, paths: string[], objective = `Objective for ${role}`) => ({
        agent: role,
        description: `Typed ${role}`,
        prompt: JSON.stringify({
          paths,
          objective,
          decisions: [],
          evidence: [],
          prerequisites: [],
          expected_result: "Expected result",
        }),
      })

      const parent = "ses_AttributionParent1"
      const parentAgent = "stack-orchestrator"
      const parentContext = await beginTurn(parent, parentAgent, "Implement the requested source change", "msg_parent_1")
      await expectRole(parent, "direct", "no handoff yet")

      const auto = "ses_AttributionAuto1"
      await beginTurn(auto, "stack-auto", "Change one assigned file", "msg_auto_1")
      await expectRole(auto, "direct", "routine stack-auto work has no handoff")

      const typedChild = async (
        id: string,
        role: string,
        sessionID: string,
        paths: string[],
        expected: string,
      ) => {
        const input = typedInput(role, paths)
        await run(toolHooks, "execute.before", {
          sessionID: parent, agent: parentAgent, tool: "subagent", id, input,
        })
        await beginTurn(sessionID, role, "Apply the typed assignment.", `msg_${id}`)
        await expectRole(sessionID, expected, `${role} first request before parent completion`)
        await run(toolHooks, "execute.after", {
          sessionID: parent,
          agent: parentAgent,
          tool: "subagent",
          id,
          status: "completed",
          input,
          result: { metadata: { sessionID } },
        })
        await expectRole(sessionID, expected, `${role} request after parent completion`)
        if (role === "stack-developer") {
          await expectRole(sessionID, "compaction", `${role} keeps non-primary kinds`, "compaction")
        }
      }

      await typedChild("call_developer", "stack-developer", "ses_AttributionDeveloper1",
        ["src/calc.py"], "worker")
      await typedChild("call_tester", "stack-tester", "ses_AttributionTester1",
        ["tests/test_calc.py"], "worker")
      const contextTools = async (text?: string) => {
        const context = {
          sessionID: parent,
          agent: parentAgent,
          model: { id: "auto" },
          system: [] as Array<{ type: "text"; text: string }>,
          messages: text === undefined
            ? parentContext.messages
            : [{ role: "user", content: [{ type: "text", text }], metadata: {} }],
          tools: { read: {}, write: {}, edit: {}, subagent: {} },
        }
        await run(sessionHooks, "context", context)
        return context.tools
      }
      const childEdit = async (sessionID: string, agent: string, path: string) => {
        await run(toolHooks, "execute.after", {
          sessionID, agent, tool: "write", status: "completed", input: { path }, result: {},
        })
      }
      await childEdit("ses_AttributionDeveloper1", "stack-developer", "src/calc.py")
      assert.ok("subagent" in await contextTools(),
        "partial completion keeps legitimate continuation delegation available")
      await childEdit("ses_AttributionTester1", "stack-tester", "tests/test_calc.py")
      assert.equal("subagent" in await contextTools(), false,
        "completed developer and tester path edits hide duplicate delegation for the turn")
      assert.ok("subagent" in await contextTools(
        "Fix src/calc.py and tests/test_calc.py, then review the change."),
        "requested review keeps delegation available on the same turn")
      assert.ok("subagent" in await contextTools(
        "Fix src/calc.py and tests/test_calc.py, then run the approved checks."),
        "requested checks keep delegation available on the same turn")
      rolePermissions = {
        "stack-developer": [{ action: "edit", resource: "src/calc.py", effect: "allow" }],
        "stack-tester": [
          { action: "edit", resource: "tests/test_calc.py", effect: "allow" },
          { action: "shell", resource: "python3 -I -B tests/test_calc.py", effect: "allow" },
        ],
        "stack-reviewer": [],
      }
      assert.ok("subagent" in await contextTools(),
        "approved dependent checks keep delegation available")
      assert.equal("subagent" in await contextTools(
        "Fix the add function in sum.py so it returns a + b. In tests/test_sum.py add a regression assertion "
        + "for add(2, 3) == 5. Only change these two files. No commands or other edits."), false,
        "the explicit edit-only request still hides delegation after both required edits")
      rolePermissions = {
        "stack-developer": [{ action: "edit", resource: "src/**", effect: "allow" }],
        "stack-tester": [{ action: "edit", resource: "tests/**", effect: "allow" }],
        "stack-reviewer": [],
      }
      assert.ok("subagent" in await contextTools(),
        "broad edit grants keep delegation available")
      rolePermissions = {
        "stack-developer": [
          { action: "edit", resource: "*", effect: "allow" },
          { action: "shell", resource: "*", effect: "allow" },
          { action: "*", resource: "*", effect: "deny" },
          { action: "edit", resource: "src/calc.py", effect: "allow" },
        ],
        "stack-tester": [
          { action: "edit", resource: "*", effect: "allow" },
          { action: "shell", resource: "*", effect: "allow" },
          { action: "*", resource: "*", effect: "deny" },
          { action: "edit", resource: "tests/test_calc.py", effect: "allow" },
        ],
        "stack-reviewer": [],
      }
      assert.equal("subagent" in await contextTools(), false,
        "role wildcard deny overrides broad configured grants before exact completion")
      rolePermissions = {
        "stack-developer": [{ action: "edit", resource: "src/calc.py", effect: "allow" }],
        "stack-tester": [{ action: "edit", resource: "tests/test_calc.py", effect: "allow" }],
        "stack-reviewer": [],
      }
      assert.equal("subagent" in await contextTools(), false,
        "exact scope restores hiding after both required edits")
      const backgroundContext = {
        sessionID: parent,
        agent: parentAgent,
        model: { id: "auto" },
        system: [] as Array<{ type: "text"; text: string }>,
        messages: [
          {
            role: "user",
            content: [{ type: "text", text: "Fix src/calc.py and tests/test_calc.py. No commands or other edits." }],
            metadata: {},
          },
          {
            role: "user",
            content: [{
              type: "text",
              text: '\n<background-result kind="subagent" sessionID="ses_child" state="completed">'
                + "review check run tests</background-result>",
            }],
            metadata: {},
          },
        ],
        tools: { read: {}, write: {}, edit: {}, subagent: {} },
      }
      await run(sessionHooks, "context", backgroundContext)
      assert.equal("subagent" in backgroundContext.tools, false,
        "background results do not replace the edit-only user intent")
      await typedChild("call_reviewer", "stack-reviewer", "ses_AttributionReviewer1",
        [], "review")
      assert.ok("subagent" in await contextTools(),
        "a turn with review work keeps delegation available")
      rolePermissions = {
        "stack-developer": [{ action: "edit", resource: "src/calc.py", effect: "allow" }],
        "stack-tester": [{ action: "edit", resource: "tests/test_calc.py", effect: "allow" }],
        "stack-reviewer": [],
      }

      await expectRole(parent, "planning", "parent after a recorded typed handoff")

      // Another parent session must not inherit this parent's planning attribution.
      const otherParent = "ses_AttributionOtherParent1"
      await beginTurn(otherParent, parentAgent, "Independent parent work", "msg_other_parent_1")
      await expectRole(otherParent, "direct", "planning does not leak across parent sessions")

      await beginTurn(parent, parentAgent, "Change one assigned source file", "msg_parent_2")
      assert.ok("subagent" in await contextTools(),
        "new parent turn restores delegation after completed edits")
      await expectRole(parent, "direct", "new parent turn without handoff")

      // Unrelated roles stay direct and never inherit a parent's planning handoff.
      for (const [index, role] of ["stack-verifier", "plan-readonly", "general", "build"].entries()) {
        const session = `ses_AttributionUnrelated${index}`
        await beginTurn(session, role, `Run unrelated ${role}`, `msg_unrelated_${index}`)
        await expectRole(session, "direct", `${role} unrelated request`)
        await expectRole(session, "direct", `${role} retry remains direct`)
        await expectRole(session, "compaction", `${role} keeps non-primary kinds`, "compaction")
      }

      // A role change within one session must not retain the old actor role.
      await beginTurn(auto, "stack-developer", "Act as a worker for one turn", "msg_auto_worker")
      await expectRole(auto, "worker", "session takes the current typed actor role")
      await expectRole(auto, "worker", "worker retry keeps its role")
      await beginTurn(auto, "stack-auto", "Return to orchestration", "msg_auto_orchestrator")
      await expectRole(auto, "direct", "old actor role does not leak into the next turn")

      // A completed typed dispatch from an earlier turn must not mark a new turn as planning.
      rolePermissions = {
        "stack-developer": [{ action: "edit", resource: "src/late.py", effect: "allow" }],
        "stack-tester": [],
        "stack-reviewer": [],
      }
      const lateParent = "ses_AttributionLateParent1"
      const lateChild = "ses_AttributionLateChild1"
      await beginTurn(lateParent, parentAgent, "First late-parent turn", "msg_late_1")
      await expectRole(lateParent, "direct", "late parent starts direct")
      const lateInput = typedInput("stack-developer", ["src/late.py"])
      await run(toolHooks, "execute.before", {
        sessionID: lateParent, agent: parentAgent, tool: "subagent", id: "call_late", input: lateInput,
      })
      await beginTurn(lateChild, "stack-developer", "Apply late assignment", "msg_late_child")
      await expectRole(lateChild, "worker", "late typed child before completion")
      await beginTurn(lateParent, parentAgent, "Second late-parent turn", "msg_late_2")
      await expectRole(lateParent, "direct", "new turn before old dispatch completes")
      await run(toolHooks, "execute.after", {
        sessionID: lateParent,
        agent: parentAgent,
        tool: "subagent",
        id: "call_late",
        status: "completed",
        input: lateInput,
        result: { metadata: { sessionID: lateChild } },
      })
      await expectRole(lateParent, "direct", "old dispatch completion does not leak into new turn")
      await expectRole(lateChild, "worker", "late child remains attributed after completion")

      // A completed dispatch cannot hijack a child session owned by another parent.
      rolePermissions = {
        "stack-developer": [{ action: "edit", resource: "src/foreign.py", effect: "allow" }],
        "stack-tester": [],
        "stack-reviewer": [],
      }
      const foreignParent = "ses_AttributionForeignParent1"
      await beginTurn(foreignParent, parentAgent, "Foreign parent turn", "msg_foreign_1")
      const foreignInput = typedInput("stack-developer", ["src/foreign.py"])
      await run(toolHooks, "execute.before", {
        sessionID: foreignParent, agent: parentAgent, tool: "subagent", id: "call_foreign", input: foreignInput,
      })
      await run(toolHooks, "execute.after", {
        sessionID: foreignParent,
        agent: parentAgent,
        tool: "subagent",
        id: "call_foreign",
        status: "completed",
        input: foreignInput,
        result: { metadata: { sessionID: "ses_AttributionDeveloper1" } },
      })
      await expectRole(foreignParent, "direct", "foreign child session does not authorize planning")
      await expectRole("ses_AttributionDeveloper1", "worker", "existing child keeps its attribution")

      // Failed typed dispatches do not mark planning; a retry that completes does.
      rolePermissions = {
        "stack-developer": [],
        "stack-tester": [{ action: "edit", resource: "tests/test_retry.py", effect: "allow" }],
        "stack-reviewer": [],
      }
      const retryParent = "ses_AttributionRetryParent1"
      const retryChild = "ses_AttributionRetryChild1"
      await beginTurn(retryParent, parentAgent, "Retry parent turn", "msg_retry_1")
      const retryInput = typedInput("stack-tester", ["tests/test_retry.py"])
      await run(toolHooks, "execute.before", {
        sessionID: retryParent, agent: parentAgent, tool: "subagent", id: "call_retry", input: retryInput,
      })
      await run(toolHooks, "execute.after", {
        sessionID: retryParent, agent: parentAgent, tool: "subagent", id: "call_retry",
        status: "error", input: retryInput,
      })
      await expectRole(retryParent, "direct", "failed typed dispatch leaves parent direct")
      await run(toolHooks, "execute.before", {
        sessionID: retryParent, agent: parentAgent, tool: "subagent", id: "call_retry", input: retryInput,
      })
      await beginTurn(retryChild, "stack-tester", "Apply retried assignment", "msg_retry_child")
      await expectRole(retryChild, "worker", "retry child first request")
      await expectRole(retryChild, "worker", "retry child repeated request")
      await run(toolHooks, "execute.after", {
        sessionID: retryParent,
        agent: parentAgent,
        tool: "subagent",
        id: "call_retry",
        status: "completed",
        input: retryInput,
        result: { metadata: { sessionID: retryChild } },
      })
      await expectRole(retryParent, "planning", "completed retry marks parent planning")
      await expectRole(retryChild, "worker", "retry child remains worker after completion")

      // Ordinary orchestrator participates in typed assignment checks and completion suppression.
      rolePermissions = {
        "stack-developer": [{ action: "edit", resource: "src/orch.py", effect: "allow" }],
        "stack-tester": [{ action: "edit", resource: "tests/test_orch.py", effect: "allow" }],
        "stack-reviewer": [],
      }
      const orchestratorParent = "ses_AttributionOrchestratorParent1"
      const orchestratorDeveloper = "ses_AttributionOrchestratorDeveloper1"
      const orchestratorTester = "ses_AttributionOrchestratorTester1"
      const orchestratorPrompt = "Fix src/orch.py and tests/test_orch.py. No commands or other edits."
      await beginTurn(orchestratorParent, "orchestrator", orchestratorPrompt, "msg_orch_1")
      const orchestratorContext = async () => {
        const context = {
          sessionID: orchestratorParent,
          agent: "orchestrator",
          model: { id: "auto" },
          system: [] as Array<{ type: "text"; text: string }>,
          messages: [{
            role: "user",
            content: [{ type: "text", text: orchestratorPrompt }],
            metadata: {},
          }],
          tools: { read: {}, write: {}, edit: {}, subagent: {} },
        }
        await run(sessionHooks, "context", context)
        return context
      }
      const initialOrchestrator = await orchestratorContext()
      assert.ok("subagent" in initialOrchestrator.tools)
      const orchestratorGuidance = initialOrchestrator.system
        .map((part) => part.text).join("\n")
      assert.ok(orchestratorGuidance.includes("Orchestrate the outcome"))
      assert.ok(!orchestratorGuidance.includes("Read-only coordinator"))
      const orchDeveloperInput = typedInput("stack-developer", ["src/orch.py"])
      await run(toolHooks, "execute.before", {
        sessionID: orchestratorParent, agent: "orchestrator", tool: "subagent",
        id: "call_orch_developer", input: orchDeveloperInput,
      })
      await beginTurn(orchestratorDeveloper, "stack-developer", "Apply typed assignment.", "msg_orch_dev")
      await expectRole(orchestratorDeveloper, "worker", "orchestrator typed developer attribution")
      await run(toolHooks, "execute.after", {
        sessionID: orchestratorParent, agent: "orchestrator", tool: "subagent",
        id: "call_orch_developer", status: "completed", input: orchDeveloperInput,
        result: { metadata: { sessionID: orchestratorDeveloper } },
      })
      const orchTesterInput = typedInput("stack-tester", ["tests/test_orch.py"])
      await run(toolHooks, "execute.before", {
        sessionID: orchestratorParent, agent: "orchestrator", tool: "subagent",
        id: "call_orch_tester", input: orchTesterInput,
      })
      await beginTurn(orchestratorTester, "stack-tester", "Apply typed assignment.", "msg_orch_test")
      await expectRole(orchestratorTester, "worker", "orchestrator typed tester attribution")
      await run(toolHooks, "execute.after", {
        sessionID: orchestratorParent, agent: "orchestrator", tool: "subagent",
        id: "call_orch_tester", status: "completed", input: orchTesterInput,
        result: { metadata: { sessionID: orchestratorTester } },
      })
      await childEdit(orchestratorDeveloper, "stack-developer", "src/orch.py")
      assert.ok("subagent" in (await orchestratorContext()).tools,
        "partial orchestrator completion keeps delegation available")
      await childEdit(orchestratorTester, "stack-tester", "tests/test_orch.py")
      const completedOrchestrator = await orchestratorContext()
      assert.equal("subagent" in completedOrchestrator.tools, false,
        "completed orchestrator edits hide duplicate delegation for the turn")
    } finally {
      dispose?.()
      finishEvents?.()
      await Promise.resolve()
    }
  } finally {
    if (previousState === undefined) delete process.env.XDG_STATE_HOME
    else process.env.XDG_STATE_HOME = previousState
    await rm(root, { recursive: true, force: true })
  }
})
