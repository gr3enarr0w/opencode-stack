export type PermissionEffect = "allow" | "deny" | "ask"

export type ConfiguredScopeRule = {
  action: string
  resource: string
  effect: PermissionEffect
  meaning: string
}

export type ConfiguredScopeSummary = {
  agentID: string
  rules: ConfiguredScopeRule[]
  unknown: string[]
}

export type ScopeOfferFormOption = { value: string; label: string }

export type ScopeOfferForm = {
  sessionID: string
  title: string
  fields: Array<{
    key: string
    type: "string"
    required: boolean
    custom: boolean
    title: string
    description: string
    options: ScopeOfferFormOption[]
  }>
}

export type ScopeOfferFormRef = { sessionID: string; formID: string }

export type ScopeOfferFormState = {
  status: string
  answer?: Record<string, unknown>
}

export type ScopeOfferDeps = {
  interactive?: boolean
  env?: Record<string, string | undefined>
  argv?: readonly string[]
  stdinIsTTY?: boolean
  stdoutIsTTY?: boolean
  getAgent?: (agentID: string) => Promise<unknown>
  createForm?: (input: ScopeOfferForm) => Promise<{ id: string }>
  getForm?: (ref: ScopeOfferFormRef) => Promise<{ state: ScopeOfferFormState }>
  cancelForm?: (ref: ScopeOfferFormRef) => Promise<unknown>
  signal?: AbortSignal
  pollIntervalMs?: number
  timeoutMs?: number
  now?: () => number
  sleep?: (ms: number) => Promise<void>
}

export type ScopeOfferInput = {
  sessionID: string
  agent: string
  modelID: string
  adaptiveDelivery?: unknown
  alreadyOffered: boolean
}

export type ScopeOfferStatus =
  | "skipped"
  | "unavailable"
  | "use"
  | "keep-native"
  | "dismissed"
  | "timed_out"

export type ScopeOfferOutcome = {
  status: ScopeOfferStatus
  reason?: string
}

const MAX_RULES_DISPLAYED = 24
const EFFECT_MEANINGS: Record<PermissionEffect, string> = {
  allow: "configured allow",
  deny: "configured deny (not a runtime user denial)",
  ask: "configured ask; a user decision is required and may be denied at runtime",
}
const EFFECTS = new Set<PermissionEffect>(["allow", "deny", "ask"])
const TRUSTED_FALSE = new Set(["0", "false", "no", "off"])
const HEADLESS_COMMANDS = new Set(["run", "mini", "serve", "attach", "web", "acp"])
const VALUE_FLAGS = new Set([
  "--prompt", "-p", "--model", "-m", "--agent", "--title", "--session", "-s",
  "--config", "--log-level", "--port", "--hostname", "--variant", "--cwd", "--directory",
])
const CREDENTIALS = /\b(?:bearer\s+\S+|(?:api[_ -]?key|password|secret|access[_ -]?token|refresh[_ -]?token)\s*[:=]\s*\S+|\b(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{8,})/i

function displayValue(value: string) {
  const cleaned = value.replace(/[\u0000-\u001f\u007f]+/g, " ").trim().slice(0, 160)
  if (!cleaned) return "(empty)"
  return CREDENTIALS.test(cleaned) ? "[credential omitted]" : cleaned
}

function addUnknown(unknown: string[], seen: Set<string>, message: string) {
  if (seen.has(message)) return
  seen.add(message)
  unknown.push(message)
}

export function summarizeConfiguredScope(agentID: string, permissions: unknown): ConfiguredScopeSummary {
  const rules: ConfiguredScopeRule[] = []
  const unknown: string[] = []
  const seen = new Set<string>()
  if (!Array.isArray(permissions)) {
    addUnknown(unknown, seen, `agent ${agentID}: configured permission rules are unavailable`)
    return { agentID, rules, unknown }
  }
  for (const item of permissions) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      addUnknown(unknown, seen, `agent ${agentID}: an unsupported permission rule was omitted`)
      continue
    }
    const record = item as Record<string, unknown>
    const { action, resource, effect } = record
    if (typeof action !== "string" || !action.trim()
        || typeof resource !== "string" || !resource.trim()
        || typeof effect !== "string" || !EFFECTS.has(effect as PermissionEffect)) {
      addUnknown(unknown, seen, `agent ${agentID}: an unsupported permission rule was omitted`)
      continue
    }
    const typedEffect = effect as PermissionEffect
    rules.push({
      action: displayValue(action),
      resource: displayValue(resource),
      effect: typedEffect,
      meaning: EFFECT_MEANINGS[typedEffect],
    })
  }
  if (rules.length > MAX_RULES_DISPLAYED) {
    rules.length = MAX_RULES_DISPLAYED
    addUnknown(unknown, seen, `agent ${agentID}: additional configured rules were omitted`)
  }
  return { agentID, rules, unknown }
}

export function formatScopeOfferDescription(summary: ConfiguredScopeSummary) {
  const ruleLines = summary.rules.length
    ? summary.rules.map((rule) =>
      `- ${rule.effect} ${rule.action} ${rule.resource} (${rule.meaning})`).join("\n")
    : "- No configured permission rules were reported by OpenCode for this agent."
  const unknownLines = summary.unknown.length
    ? `\nIncomplete scope details:\n${summary.unknown.map((item) => `- ${item}`).join("\n")}`
    : ""
  return [
    `Auto scoped workflow offer for agent "${summary.agentID}" with local-gateway/auto.`,
    "Offer: routine changes can stay direct within existing permissions; coordinated tasks may delegate to native general workers only when tools and permissions allow. This offer does not grant, change, or widen permissions. Missing scope must be requested explicitly; a denial stops access to that resource.",
    `Configured permission rules reported by OpenCode (pending or saved rules; not a complete effective list):\n${ruleLines}${unknownLines}`,
    "Not fully known here: built-in defaults, wildcard matching and rule precedence, configuration merge order, other agents' rules, and runtime user denials remain unknown and in force. Configured deny rules are configuration denials, not runtime user denials. Configured ask rules require your decision at runtime and may be denied.",
    'Choose "Use scoped Auto workflow" to keep the scoped workflow, or "Keep native behavior" to disable Auto scoped delivery for this session. Neither choice changes settings or permissions.',
  ].join("\n\n")
}

export function buildScopeOfferForm(sessionID: string, summary: ConfiguredScopeSummary): ScopeOfferForm {
  return {
    sessionID,
    title: "Auto scoped workflow and configured permissions",
    fields: [{
      key: "decision",
      type: "string",
      required: true,
      custom: false,
      title: "Auto scoped workflow offer",
      description: formatScopeOfferDescription(summary),
      options: [
        { value: "use", label: "Use scoped Auto workflow" },
        { value: "keep-native", label: "Keep native behavior" },
      ],
    }],
  }
}

export function projectConfigurationTrusted(env: Record<string, string | undefined> = process.env) {
  const raw = env.OPENCODE_DISABLE_PROJECT_CONFIG
  if (raw === undefined || raw === "") return true
  return TRUSTED_FALSE.has(raw.trim().toLowerCase())
}

function cliArguments(argv: readonly string[]) {
  const first = argv[1]
  if (!first || HEADLESS_COMMANDS.has(first) || first.startsWith("-")) return argv.slice(1)
  return argv.slice(2)
}

function hasHeadlessCommand(argv: readonly string[]) {
  const args = cliArguments(argv)
  for (let index = 0; index < args.length; index++) {
    const token = args[index]
    if (!token) continue
    if (token === "--") return false
    if (token.startsWith("-")) {
      if (VALUE_FLAGS.has(token)) index++
      continue
    }
    return HEADLESS_COMMANDS.has(token)
  }
  return false
}

export function isInteractiveScopeSurface(options: {
  argv?: readonly string[]
  stdinIsTTY?: boolean
  stdoutIsTTY?: boolean
} = {}) {
  const stdinTTY = options.stdinIsTTY
    ?? (process.stdin as { isTTY?: boolean } | undefined)?.isTTY
  const stdoutTTY = options.stdoutIsTTY
    ?? (process.stdout as { isTTY?: boolean } | undefined)?.isTTY
  if (stdinTTY !== true || stdoutTTY !== true) return false
  return !hasHeadlessCommand(options.argv ?? process.argv)
}

export async function offerOrdinaryScope(
  input: ScopeOfferInput,
  deps: ScopeOfferDeps = {},
): Promise<ScopeOfferOutcome> {
  const interactive = deps.interactive
    ?? isInteractiveScopeSurface({
      argv: deps.argv,
      stdinIsTTY: deps.stdinIsTTY,
      stdoutIsTTY: deps.stdoutIsTTY,
    })
  if (!interactive) return { status: "skipped", reason: "non-interactive" }
  if (!projectConfigurationTrusted(deps.env)) return { status: "skipped", reason: "untrusted-project" }
  if (input.alreadyOffered) return { status: "skipped", reason: "already-offered" }
  if (input.agent !== "build" || input.modelID !== "auto") {
    return { status: "skipped", reason: "not-ordinary-auto" }
  }
  if (input.adaptiveDelivery === false) return { status: "skipped", reason: "adaptive-disabled" }
  if (typeof deps.createForm !== "function") {
    return { status: "unavailable", reason: "form-unavailable" }
  }

  let permissions: unknown
  try {
    const agent = await deps.getAgent?.("build")
    permissions = (agent as { data?: { permissions?: unknown } } | undefined)?.data?.permissions
  } catch {
    permissions = undefined
  }
  const summary = summarizeConfiguredScope("build", permissions)

  let form: { id: string }
  try {
    form = await deps.createForm(buildScopeOfferForm(input.sessionID, summary))
  } catch {
    return { status: "unavailable", reason: "form-create-failed" }
  }
  if (!form || typeof form.id !== "string" || !form.id) {
    return { status: "unavailable", reason: "form-create-failed" }
  }
  const ref = { sessionID: input.sessionID, formID: form.id }
  const now = deps.now ?? Date.now
  const sleep = deps.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)))
  const deadline = now() + (deps.timeoutMs ?? 180_000)
  const pollInterval = deps.pollIntervalMs ?? 600
  try {
    while (!deps.signal?.aborted && now() < deadline) {
      let state: ScopeOfferFormState | undefined
      try {
        state = (await deps.getForm?.(ref))?.state
      } catch {
        return { status: "dismissed", reason: "form-read-failed" }
      }
      if (!state) return { status: "dismissed", reason: "form-read-failed" }
      if (state.status === "answered") {
        const decision = state.answer?.decision
        if (decision === "use" || decision === "keep-native") {
          return { status: decision }
        }
        return { status: "dismissed" }
      }
      if (state.status !== "pending") return { status: "dismissed" }
      await sleep(pollInterval)
    }
    return { status: deps.signal?.aborted ? "dismissed" : "timed_out" }
  } finally {
    try {
      await deps.cancelForm?.(ref)
    } catch {
      // Dismissal or cancellation failure must not break the session.
    }
  }
}
