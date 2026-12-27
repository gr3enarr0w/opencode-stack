import assert from "node:assert/strict"
import test from "node:test"
import {
  createOrchestratorTurnGuard,
} from "./plugins/local-routing/orchestrator-turn.ts"

const parent = "ses_orchestrator_parent"
const orchestrator = "orchestrator"

function userMessage(content: string, id: string) {
  return { role: "user", content, metadata: { messageID: id } }
}

function assistantCall(input: Record<string, unknown>, callID = "call_1") {
  return {
    role: "assistant",
    content: [{
      type: "tool",
      tool: "subagent",
      callID,
      state: { status: "completed", input },
    }],
  }
}

function backgroundResult(childID: string, text = "done") {
  return {
    role: "user",
    content: `<background-result>${text}</background-result>`,
    metadata: { source: "subagent", childID, state: "completed" },
  }
}

function permissionDenied(input: unknown, tool = "edit", agent = orchestrator, sessionID = parent) {
  return {
    sessionID,
    agent,
    tool,
    id: "call_denied",
    status: "error",
    input,
    error: { _tag: "Tool.Error", error: { _tag: "Permission.BlockedError" } },
  }
}

const editA = { agent: "general", description: "EDIT src/a.ts", prompt: "private assignment A" }
const editB = { agent: "general", description: "EDIT src/b.ts", prompt: "private assignment B" }

test("blocks duplicate identical worker assignments in one turn but allows independent workers and fresh turns", () => {
  const guard = createOrchestratorTurnGuard({ agents: ["orchestrator"] })
  guard.context({
    sessionID: parent,
    agent: orchestrator,
    messages: [userMessage("Implement both files", "msg_1")],
  })
  guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "subagent", id: "call_a", input: editA,
  })
  let duplicate = ""
  try {
    guard.beforeTool({
      sessionID: parent, agent: orchestrator, tool: "subagent", id: "call_a2", input: { ...editA },
    })
  } catch (error) {
    duplicate = error instanceof Error ? error.message : String(error)
  }
  assert.match(duplicate, /Duplicate identical worker assignment/)
  assert.equal(duplicate.includes("private assignment A"), false)
  assert.doesNotThrow(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "subagent", id: "call_b", input: editB,
  }))
  assert.doesNotThrow(() => guard.beforeTool({
    sessionID: parent,
    agent: orchestrator,
    tool: "subagent",
    id: "call_other_agent",
    input: { ...editA, agent: "stack-tester" },
  }))

  guard.context({
    sessionID: parent,
    agent: orchestrator,
    messages: [userMessage("Implement both files", "msg_1"), userMessage("Next request", "msg_2")],
  })
  assert.doesNotThrow(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "subagent", id: "call_a_next", input: editA,
  }))
})

test("reconciles subagent inputs from native context messages after resume", () => {
  const guard = createOrchestratorTurnGuard({ agents: ["orchestrator"] })
  const toolCalls = [{
    id: "call_json",
    function: { name: "subagent", arguments: JSON.stringify(editB) },
  }]
  guard.context({
    sessionID: parent,
    agent: orchestrator,
    messages: [
      userMessage("Prior turn", "msg_old"),
      assistantCall({ ...editA, prompt: "old turn assignment" }, "call_old"),
      userMessage("Implement both files", "msg_current"),
      assistantCall(editA, "call_a"),
      { role: "assistant", toolCalls },
      backgroundResult("ses_child_a"),
    ],
  })
  assert.throws(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "subagent", id: "call_a2", input: { ...editA },
  }), /Duplicate identical worker assignment/)
  assert.throws(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "subagent", id: "call_b2", input: { ...editB },
  }), /Duplicate identical worker assignment/)
  assert.doesNotThrow(() => guard.beforeTool({
    sessionID: parent,
    agent: orchestrator,
    tool: "subagent",
    id: "call_c",
    input: { ...editA, prompt: "independent assignment C" },
  }))
})

test("a permission denial blocks retries and tool fallback for the rest of the user turn", () => {
  const guard = createOrchestratorTurnGuard({ agents: ["orchestrator"] })
  guard.context({
    sessionID: parent,
    agent: orchestrator,
    messages: [userMessage("Edit src/a.ts", "msg_1")],
  })
  guard.afterTool(permissionDenied({ path: "src/a.ts" }))
  for (const tool of ["edit", "write", "bash", "subagent"]) {
    assert.throws(() => guard.beforeTool({
      sessionID: parent,
      agent: orchestrator,
      tool,
      id: `fallback_${tool}`,
      input: { path: "src/a.ts", agent: "general", prompt: "private fallback" },
    }), /Permission denial/)
  }
  assert.doesNotThrow(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "read", id: "read_ok", input: { filePath: "src/a.ts" },
  }))

  guard.afterTool(permissionDenied({ filePath: "secrets.txt" }, "read"))
  assert.throws(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "read", id: "read_retry", input: { filePath: "secrets.txt" },
  }), /Permission denial/)
  assert.doesNotThrow(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "read", id: "read_other", input: { filePath: "src/a.ts" },
  }))

  guard.context({
    sessionID: parent,
    agent: orchestrator,
    messages: [userMessage("Edit src/a.ts", "msg_1"), userMessage("Fresh permission request", "msg_2")],
  })
  assert.doesNotThrow(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "edit", id: "fresh_edit", input: { path: "src/a.ts" },
  }))
})

test("worker permission denials propagate to the parent turn and block delegation fallback", () => {
  const guard = createOrchestratorTurnGuard({ agents: ["orchestrator"] })
  guard.context({
    sessionID: parent,
    agent: orchestrator,
    messages: [userMessage("Delegate src/a.ts", "msg_1")],
  })
  const child = "ses_worker_child"
  guard.afterTool(permissionDenied({ path: "src/a.ts" }, "edit", "stack-developer", child))
  assert.doesNotThrow(() => guard.beforeTool({
    sessionID: "ses_unrelated", agent: "stack-developer", tool: "write", id: "unrelated_write", input: { path: "src/a.ts" },
  }))

  guard.afterTool({
    sessionID: parent,
    agent: orchestrator,
    tool: "subagent",
    id: "dispatch_1",
    status: "completed",
    input: editA,
    result: { metadata: { sessionID: child } },
  })
  assert.throws(() => guard.beforeTool({
    sessionID: child, agent: "stack-developer", tool: "write", id: "child_fallback", input: { path: "src/a.ts" },
  }), /Permission denial/)
  assert.throws(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "edit", id: "direct_fallback", input: { path: "src/a.ts" },
  }), /Permission denial/)
  assert.throws(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "subagent", id: "worker_fallback", input: editB,
  }), /Permission denial/)
})

test("reconciles a denied background worker through context messages after resume", () => {
  const guard = createOrchestratorTurnGuard({ agents: ["orchestrator"] })
  const child = "ses_background_child"
  guard.afterTool(permissionDenied({ path: "src/b.ts" }, "edit", "stack-developer", child))
  guard.context({
    sessionID: parent,
    agent: orchestrator,
    messages: [
      userMessage("Delegate src/b.ts", "msg_resume"),
      backgroundResult(child, "blocked by permissions"),
    ],
  })
  assert.throws(() => guard.beforeTool({
    sessionID: parent, agent: orchestrator, tool: "write", id: "fallback", input: { path: "src/b.ts" },
  }), /Permission denial/)
})

test("cleanup forgets session state and grants no extra authority", () => {
  const guard = createOrchestratorTurnGuard({ agents: ["stack-orchestrator", "stack-auto"] })
  guard.context({
    sessionID: parent,
    agent: "stack-auto",
    messages: [userMessage("Edit src/a.ts", "msg_1")],
  })
  guard.beforeTool({ sessionID: parent, agent: "stack-auto", tool: "subagent", id: "c1", input: editA })
  guard.cleanup(parent)
  assert.doesNotThrow(() => guard.beforeTool({
    sessionID: parent, agent: "stack-auto", tool: "subagent", id: "c2", input: editA,
  }))
  assert.doesNotThrow(() => guard.beforeTool({
    sessionID: parent, agent: "stack-developer", tool: "subagent", id: "c3", input: editB,
  }))
})
