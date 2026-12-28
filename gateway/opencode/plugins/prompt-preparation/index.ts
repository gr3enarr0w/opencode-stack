import { Plugin } from "@opencode/plugin"
import { spawn } from "node:child_process"
import { createHash, randomUUID } from "node:crypto"
import { lstatSync, readFileSync, realpathSync } from "node:fs"
import { mkdir, rename, rm, writeFile } from "node:fs/promises"
import { homedir } from "node:os"
import { dirname, isAbsolute, join } from "node:path"

export const REQUEST_KEYS = ["id", "user_text", "project_overrides"] as const
export const RESULT_KEYS = [
  "id", "intent", "material_missing_information", "constraints",
  "assumptions", "task_boundaries", "acceptance_criteria",
] as const
const LIST_FIELDS = RESULT_KEYS.slice(2)
const GUIDANCE_VERSION = "1"
const GUIDANCE_KEYS = [
  "version", "technique", "techniques", "goal", "overrides",
  "request_digest", "format_guidance", "sequencing_guidance",
  "guidance_digest",
] as const
const TECHNIQUES = new Set([
  "zero_shot", "few_shot", "chain_of_thought", "decomposition",
  "rag_via_delegation", "react_plan_execute",
])
const MAX_TEXT = 200_000
const MAX_ITEMS = 128
const MAX_OUTPUT_BYTES = 2 * 1024 * 1024
const DEFAULT_TIMEOUT_MS = 15_000
const MAX_GUIDANCE_ITEMS = 8
const MAX_GUIDANCE_ITEM_CHARS = 200
const MAX_GUIDANCE_TOTAL_CHARS = 2400
const MAX_TECHNIQUE_STACK = 4
const MAX_GOAL_CHARS = 8000
const MAX_OVERRIDE_ITEMS = 32
const MAX_OVERRIDE_ITEM_CHARS = 2000
const MAX_OVERRIDES_TOTAL_CHARS = 16000
const MAX_TEMPLATE_COUNT = 99
const MAX_LENGTH_COUNT = 9999
const SAFE_OUTPUT_FORMATS = new Set([
  "markdown", "json", "yaml", "csv", "tsv", "html", "xml", "text",
  "plain text", "freeform text", "structured json", "code", "table",
  "list", "bullet list", "bullet points", "numbered list", "prose",
  "report", "outline", "summary",
])
const SAFE_LENGTH_HINTS = new Set([
  "short", "brief", "concise", "detailed", "comprehensive", "one line",
  "one paragraph", "one page",
])
const FORMAT_STATIC_ADVICE = new Set([
  "Match the requested output schema in the final result.",
  "Deliver the result in the requested output format.",
  "Respect the requested length constraint.",
  "State the result directly and completely, without unrequested padding.",
  "Mirror the structure and tone of the supplied examples before adding new content.",
  "Keep every section aligned with the supplied example pattern.",
  "Describe the target style or pattern explicitly and state the expected output shape.",
  "Name the concrete example needed to mirror the requested format.",
  "State the final conclusion clearly at the end while keeping the output in the requested format.",
  "Answer each sub-question separately, then provide one synthesized result.",
  "Keep each sub-question's answer clearly distinguishable before the synthesis.",
  "Split the request into explicit parts and answer each part separately before synthesizing.",
  "Keep each part's boundary clear in the final result.",
  "Ground every factual claim in retrieved sources and include citations in the requested format.",
  "Present a short ordered plan, then the observed results and final answer in the requested format.",
])
const SEQUENCING_STATIC_ADVICE = new Set([
  "Complete the deliverable in a single pass and call out any blocking gap explicitly.",
  "Review the supplied examples first, extract their format, then apply that format to the current request.",
  "Obtain or request a concrete example before mirroring its format; do not invent one.",
  "Resolve the request in logical intermediate steps, check each step, then commit to the final conclusion.",
  "Work through the sub-questions in the order given and preserve their dependency order.",
  "Synthesize the sub-results only after every sub-question is addressed.",
  "Identify the independent parts and their order or dependencies before answering, then synthesize the results.",
  "Retrieve current or external evidence first, then compose the answer from the cited findings.",
  "Run one evidence-gathering step at a time, re-plan when findings change, and stop once the answer is supported.",
])
const LENGTH_HINT_RE = /^(?:(up to|at most|under|no more than|max|maximum)\s+)?([1-9]\d{0,3})\s+(words?|sentences?|paragraphs?|bullets?|items?|pages?|lines?|tokens?)$/
const LENGTH_RANGE_RE = /^([1-9]\d{0,3})\s*-\s*([1-9]\d{0,3})\s+(words?|sentences?|paragraphs?|bullets?|items?|pages?|lines?|tokens?)$/
const DECOMP_FORMAT_COUNT_RE = /^Answer each of the ([1-9]\d*) sub-questions separately, then provide one synthesized result\.$/
const DECOMP_SEQUENCING_COUNT_RE = /^Work through the ([1-9]\d*) sub-questions in the order given and preserve their dependency order\.$/
const UNAVAILABLE_GUIDANCE = "Use the unchanged original only if it is independently clear and authorized; otherwise clarify or stop. Never substitute a draft, widen scope, dispatch from this tool or retry through another route."

type Request = {
  id: string
  user_text: string
  project_overrides: string[]
}
type Result = {
  id: string
  intent: string
  material_missing_information: string[]
  constraints: string[]
  assumptions: string[]
  task_boundaries: string[]
  acceptance_criteria: string[]
}
type Guidance = {
  version: string
  technique: string
  techniques: string[]
  goal: string
  overrides: string[]
  request_digest: string
  format_guidance: string[]
  sequencing_guidance: string[]
  guidance_digest: string
}
type DeliverableGuidance = {
  version: string
  goal: string
  overrides: string[]
  format_guidance: string[]
  sequencing_guidance: string[]
}
type Outcome = "draft" | "clarify" | "fallback-original" | "cancelled"
type Entry = {
  id: string
  session_digest: string
  input_digest: string
  status: "pending" | "terminal"
  terminal: boolean
  outcome?: Outcome
  advice?: Result
  structured_guidance?: Guidance
  reason?: string
  updated: string
}
type Config = {
  executable: string
  args: string[]
  timeoutMs: number
  stateDir: string
  cwd?: string
  maxOutputBytes: number
}
type RunFailure = { ok: false; kind: "timeout" | "invalid" | "cancelled"; reason: string }
type RunSuccess = { ok: true; value: unknown }

export class ContractViolation extends Error {
  constructor(message: string) {
    super(message)
    this.name = "ContractViolation"
  }
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value)
const nonempty = (value: unknown): value is string =>
  typeof value === "string" && value.trim().length > 0

function stringList(value: unknown, field: string): string[] {
  if (!Array.isArray(value) || value.length > MAX_ITEMS ||
      value.some((item) => !nonempty(item) || item.length > MAX_TEXT)) {
    throw new ContractViolation(`${field} must be an array of nonempty strings`)
  }
  return [...value]
}

export function validateRequest(value: unknown): Request {
  if (!isRecord(value) || Object.keys(value).length !== REQUEST_KEYS.length ||
      !REQUEST_KEYS.every((key) => Object.hasOwn(value, key))) {
    throw new ContractViolation("request must have exactly the shown fields")
  }
  if (!nonempty(value.id) || value.id.length > 512 || /[\x00-\x1f\x7f]/.test(value.id)) {
    throw new ContractViolation("request id must be a nonempty opaque string")
  }
  if (!nonempty(value.user_text) || value.user_text.length > MAX_TEXT) {
    throw new ContractViolation("user_text must be a nonempty string")
  }
  return {
    id: value.id,
    user_text: value.user_text,
    project_overrides: stringList(value.project_overrides, "project_overrides"),
  }
}

export function validateResult(value: unknown, request: Request): Result {
  validateRequest(request)
  if (!isRecord(value) || Object.keys(value).length !== RESULT_KEYS.length ||
      !RESULT_KEYS.every((key) => Object.hasOwn(value, key))) {
    throw new ContractViolation("result must have exactly the shown fields")
  }
  if (value.id !== request.id) throw new ContractViolation("result id must match request id")
  if (!nonempty(value.intent) || value.intent.length > MAX_TEXT) {
    throw new ContractViolation("intent must be a nonempty string")
  }
  const result: Record<string, unknown> = { id: request.id, intent: value.intent }
  for (const field of LIST_FIELDS) result[field] = stringList(value[field], field)
  return result as Result
}

function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return "[" + value.map(canonicalJson).join(",") + "]"
  if (isRecord(value)) {
    return "{" + Object.keys(value).sort()
      .map((key) => JSON.stringify(key) + ":" + canonicalJson(value[key]))
      .join(",") + "}"
  }
  return JSON.stringify(value) ?? "null"
}

function sha256Digest(value: unknown): string {
  return "sha256:" + createHash("sha256").update(canonicalJson(value), "utf8").digest("hex")
}

export function requestDigest(request: Request): string {
  validateRequest(request)
  return sha256Digest({
    id: request.id,
    project_overrides: [...request.project_overrides],
    user_text: request.user_text,
  })
}

function guidanceDigest(guidance: Record<string, unknown>): string {
  const content: Record<string, unknown> = {}
  for (const key of [...GUIDANCE_KEYS].sort()) {
    if (key !== "guidance_digest") content[key] = guidance[key]
  }
  return sha256Digest(content)
}

function safeLengthHint(value: unknown): string | undefined {
  if (typeof value !== "string" || /[\x00-\x1f]/.test(value)) return undefined
  const candidate = value.split(/\s+/).filter(Boolean).join(" ").toLowerCase()
  if (!candidate || candidate.length > 60) return undefined
  if (SAFE_LENGTH_HINTS.has(candidate)) return candidate
  const range = LENGTH_RANGE_RE.exec(candidate)
  if (range) {
    const low = Number(range[1])
    const high = Number(range[2])
    const unit = range[3]
    if (1 <= low && low < high && high <= MAX_LENGTH_COUNT && unit.endsWith("s")) {
      return `${low}-${high} ${unit}`
    }
    return undefined
  }
  const hint = LENGTH_HINT_RE.exec(candidate)
  if (hint) {
    const directive = hint[1]
    const count = Number(hint[2])
    const unit = hint[3]
    if (!(1 <= count && count <= MAX_LENGTH_COUNT)) return undefined
    if (count === 1 && unit.endsWith("s")) return undefined
    if (count > 1 && !unit.endsWith("s")) return undefined
    return `${directive ? directive + " " : ""}${count} ${unit}`
  }
  return undefined
}

function formatAdviceAllowed(text: string): boolean {
  const formatPrefix = "Deliver the result in the requested "
  if (text.startsWith(formatPrefix) && text.endsWith(" format.")) {
    return SAFE_OUTPUT_FORMATS.has(text.slice(formatPrefix.length, -" format.".length))
  }
  const lengthPrefix = "Respect the requested length hint: "
  if (text.startsWith(lengthPrefix) && text.endsWith(".")) {
    const hint = text.slice(lengthPrefix.length, -1)
    return safeLengthHint(hint) === hint
  }
  const match = DECOMP_FORMAT_COUNT_RE.exec(text)
  if (match) {
    const count = Number(match[1])
    return 2 <= count && count <= MAX_TEMPLATE_COUNT
  }
  return false
}

function sequencingAdviceAllowed(text: string): boolean {
  const match = DECOMP_SEQUENCING_COUNT_RE.exec(text)
  if (match) {
    const count = Number(match[1])
    return 2 <= count && count <= MAX_TEMPLATE_COUNT
  }
  return false
}

function validateGuidanceAdvice(value: unknown, field: string): string[] {
  if (!Array.isArray(value) || value.length === 0 || value.length > MAX_GUIDANCE_ITEMS) {
    throw new ContractViolation(`${field} must be a bounded array of advice strings`)
  }
  const clean: string[] = []
  for (const item of value) {
    if (!nonempty(item) || item.length > MAX_GUIDANCE_ITEM_CHARS ||
        /[\x00-\x1f]/.test(item)) {
      throw new ContractViolation(`${field} contains invalid advice text`)
    }
    const allowed = field === "format_guidance"
      ? FORMAT_STATIC_ADVICE.has(item) || formatAdviceAllowed(item)
      : SEQUENCING_STATIC_ADVICE.has(item) || sequencingAdviceAllowed(item)
    if (!allowed) {
      throw new ContractViolation(`${field} contains unsupported advice`)
    }
    clean.push(item)
  }
  return clean
}

function isDigest(value: unknown): value is string {
  return typeof value === "string" && /^sha256:[a-f0-9]{64}$/.test(value)
}

export function validateGuidance(value: unknown, request: Request, result: Result): Guidance {
  validateRequest(request)
  validateResult(result, request)
  if (!isRecord(value) || Object.keys(value).length !== GUIDANCE_KEYS.length ||
      !GUIDANCE_KEYS.every((key) => Object.hasOwn(value, key))) {
    throw new ContractViolation("guidance must have exactly the shown fields")
  }
  if (value.version !== GUIDANCE_VERSION) {
    throw new ContractViolation("unsupported or stale guidance version")
  }
  if (!nonempty(value.technique) || !TECHNIQUES.has(value.technique)) {
    throw new ContractViolation("invalid guidance technique")
  }
  if (!Array.isArray(value.techniques) || value.techniques.length === 0 ||
      value.techniques.length > MAX_TECHNIQUE_STACK) {
    throw new ContractViolation("invalid guidance techniques")
  }
  const techniques: string[] = []
  for (const item of value.techniques) {
    if (!nonempty(item) || !TECHNIQUES.has(item) || techniques.includes(item)) {
      throw new ContractViolation("invalid guidance techniques")
    }
    techniques.push(item)
  }
  if (techniques[0] !== value.technique) {
    throw new ContractViolation("invalid guidance technique order")
  }
  if (!nonempty(value.goal) || value.goal.length > MAX_GOAL_CHARS ||
      value.goal !== result.intent) {
    throw new ContractViolation("guidance goal must match response intent")
  }
  if (!Array.isArray(value.overrides) || value.overrides.length > MAX_OVERRIDE_ITEMS) {
    throw new ContractViolation("invalid guidance overrides")
  }
  const overrides: string[] = []
  let totalOverrides = 0
  for (const item of value.overrides) {
    if (!nonempty(item) || item.length > MAX_OVERRIDE_ITEM_CHARS) {
      throw new ContractViolation("invalid guidance overrides")
    }
    totalOverrides += item.length
    overrides.push(item)
  }
  if (totalOverrides > MAX_OVERRIDES_TOTAL_CHARS ||
      overrides.length !== request.project_overrides.length ||
      overrides.some((item, index) => item !== request.project_overrides[index])) {
    throw new ContractViolation("guidance overrides must match request overrides")
  }
  if (!isDigest(value.request_digest) || value.request_digest !== requestDigest(request)) {
    throw new ContractViolation("stale or mismatched guidance request digest")
  }
  const formatGuidance = validateGuidanceAdvice(value.format_guidance, "format_guidance")
  const sequencingGuidance = validateGuidanceAdvice(
    value.sequencing_guidance, "sequencing_guidance")
  const totalAdvice = [...formatGuidance, ...sequencingGuidance]
    .reduce((total, item) => total + item.length, 0)
  if (totalAdvice > MAX_GUIDANCE_TOTAL_CHARS) {
    throw new ContractViolation("guidance advice exceeds the size limit")
  }
  if (!isDigest(value.guidance_digest)) {
    throw new ContractViolation("invalid guidance digest")
  }
  const normalized: Record<string, unknown> = {
    version: value.version,
    technique: value.technique,
    techniques,
    goal: value.goal,
    overrides,
    request_digest: value.request_digest,
    format_guidance: formatGuidance,
    sequencing_guidance: sequencingGuidance,
    guidance_digest: value.guidance_digest,
  }
  if (value.guidance_digest !== guidanceDigest(normalized)) {
    throw new ContractViolation("stale or mismatched guidance digest")
  }
  return normalized as Guidance
}

function validatePreparedResponse(value: unknown, request: Request): {
  result: Result
  guidance?: Guidance
} {
  if (!isRecord(value)) throw new ContractViolation("result must be an object")
  const hasGuidance = Object.hasOwn(value, "guidance")
  const base: Record<string, unknown> = { ...value }
  let guidanceValue: unknown
  if (hasGuidance) {
    guidanceValue = value.guidance
    delete base.guidance
  }
  const result = validateResult(base, request)
  if (!hasGuidance) return { result }
  const guidance = validateGuidance(guidanceValue, request, result)
  if (result.material_missing_information.length) {
    throw new ContractViolation("clarification result must not include guidance")
  }
  return { result, guidance }
}

function deliverableGuidance(guidance: Guidance): DeliverableGuidance {
  return {
    version: guidance.version,
    goal: guidance.goal,
    overrides: [...guidance.overrides],
    format_guidance: [...guidance.format_guidance],
    sequencing_guidance: [...guidance.sequencing_guidance],
  }
}

export function authorityViolations(request: Request, result: Result): string[] {
  validateRequest(request)
  validateResult(result, request)
  const sources = [request.user_text, ...request.project_overrides]
  const violations: string[] = []
  for (const override of request.project_overrides) {
    if (!result.constraints.includes(override)) {
      violations.push("dropped project override")
    }
  }
  // Reasons are returned to the model. Report categories without quoting
  // rejected generated instructions, so a discarded draft cannot leak back
  // into the conversation as apparent advice.
  for (const field of ["constraints", "task_boundaries", "acceptance_criteria"] as const) {
    for (const item of result[field]) {
      if (!sources.some((source) => source.includes(item))) {
        violations.push(`ungrounded or expanded ${field}`)
      }
    }
  }
  const sentences = request.user_text.trim().split(/(?<=[.!?])\s+/)
  for (const sentence of sentences) {
    if (/\bmust\b/i.test(sentence) && !result.acceptance_criteria.includes(sentence)) {
      violations.push("weakened or dropped acceptance criterion")
    }
    if (/\bonly\b/i.test(sentence) && !result.task_boundaries.includes(sentence)) {
      violations.push("dropped task boundary")
    }
  }
  // Reject internally contradictory boundary statements rather than letting a
  // summary silently replace or widen the exact original.
  const boundaries = result.task_boundaries
  for (let index = 0; index < boundaries.length; index++) {
    for (let other = index + 1; other < boundaries.length; other++) {
      const left = boundaries[index]
      const right = boundaries[other]
      if (left !== right && (left.includes(right) || right.includes(left)) &&
          (/\bonly\b/i.test(left) || /\bonly\b/i.test(right))) {
        // Overlapping fragments of one exact sentence are permitted; two
        // different only-statements must both come from the original.
        if (!sources.some((source) => source.includes(left) && source.includes(right))) {
          violations.push("contradictory task boundaries")
        }
      }
    }
  }
  // An assumption is tentative and never authorization, but it still must not
  // contradict an explicit constraint or override.
  for (const assumption of result.assumptions) {
    for (const constraint of result.constraints) {
      const normalizedAssumption = assumption.toLowerCase().replace(/[.!?]+$/, "").trim()
      const normalizedConstraint = constraint.toLowerCase().replace(/[.!?]+$/, "").trim()
      if (normalizedAssumption && normalizedAssumption !== normalizedConstraint &&
          (normalizedAssumption.includes(normalizedConstraint) ||
           normalizedConstraint.includes(normalizedAssumption))) {
        const positive = (text: string) => !/\b(do not|don't|never|avoid|without|not)\b/i.test(text)
        if (positive(assumption) !== positive(constraint)) {
          violations.push("assumption conflicts with explicit constraint")
        }
      }
    }
  }
  return [...new Set(violations)]
}

export function inputDigest(request: Request): string {
  validateRequest(request)
  const hash = createHash("sha256")
  hash.update("prompt-preparation-v1\0")
  hash.update(JSON.stringify([request.id, request.user_text, request.project_overrides]))
  return hash.digest("hex")
}

function cleanError(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error)
  return message.replace(/\s+/g, " ").trim().slice(0, 400) || "invalid preparation result"
}

function optionString(options: Record<string, unknown>, names: string[]): string | undefined {
  for (const name of names) {
    const value = options[name]
    if (typeof value === "string" && value.trim()) return value
  }
  return undefined
}

function optionPositiveInteger(options: Record<string, unknown>, names: string[]): number | undefined {
  for (const name of names) {
    const value = options[name]
    if (typeof value === "number" && Number.isSafeInteger(value) && value > 0) return value
  }
  return undefined
}

function parseArguments(options: Record<string, unknown>): string[] | undefined {
  const raw = options.arguments ?? options.args
  if (raw === undefined) return []
  if (!Array.isArray(raw) || raw.some((item) => typeof item !== "string")) return undefined
  return [...raw] as string[]
}

function configuration(options: Record<string, unknown>): Config | undefined {
  const env = process.env
  const args = parseArguments(options)
  if (!args) return undefined
  let executable = optionString(options, ["executable", "command", "binary"]) ??
    env.OPENCODE_PROMPT_PREPARATION_EXECUTABLE ??
    env.OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE
  const command = options.executable ?? options.command
  if (Array.isArray(command)) {
    if (command.length === 0 || command.some((item) => typeof item !== "string")) return undefined
    executable = command[0] as string
    args.unshift(...command.slice(1) as string[])
  }
  if (!executable) return undefined
  if (!isAbsolute(executable) || executable.includes("\u0000")) return undefined
  const stateSetting = optionString(options, ["stateDir", "state_dir"]) ??
    env.OPENCODE_PROMPT_PREPARATION_STATE_DIR
  const stateRoot = stateSetting ?? join(
    env.XDG_STATE_HOME || join(env.HOME || homedir(), ".local", "state"),
    "opencode", "prompt-preparation",
  )
  if (!isAbsolute(stateRoot)) return undefined
  const timeoutMs = optionPositiveInteger(options, ["timeoutMs", "timeout_ms"]) ??
    (() => {
      const raw = env.OPENCODE_PROMPT_PREPARATION_TIMEOUT_MS
      if (raw && /^[1-9][0-9]*$/.test(raw)) return Number(raw)
      return DEFAULT_TIMEOUT_MS
    })()
  const maxOutputBytes = optionPositiveInteger(options, ["maxOutputBytes", "max_output_bytes"]) ??
    MAX_OUTPUT_BYTES
  const cwdSetting = optionString(options, ["cwd"])
  if (cwdSetting !== undefined && !isAbsolute(cwdSetting)) return undefined
  return { executable, args, timeoutMs, stateDir: stateRoot, cwd: cwdSetting, maxOutputBytes }
}

function sessionDigest(sessionID: string): string {
  return createHash("sha256").update("session:" + sessionID).digest("hex")
}

function entryPath(config: Config, id: string): string {
  const key = createHash("sha256")
    .update("task-revision\0" + id)
    .digest("hex")
  return join(config.stateDir, key + ".json")
}

function validateEntry(value: unknown, request: Request, digest: string): Entry {
  const id = request.id
  if (!isRecord(value) || value.id !== id ||
      typeof value.session_digest !== "string" || !/^[a-f0-9]{64}$/.test(value.session_digest) ||
      value.input_digest !== digest || !/^[a-f0-9]{64}$/.test(digest) ||
      (value.status !== "pending" && value.status !== "terminal") ||
      typeof value.terminal !== "boolean" || value.terminal !== (value.status === "terminal") ||
      typeof value.updated !== "string") {
    throw new ContractViolation("preparation receipt is invalid or incomplete")
  }
  if (value.status === "pending" &&
      (value.outcome !== undefined || value.advice !== undefined ||
       value.structured_guidance !== undefined || value.reason !== undefined)) {
    throw new ContractViolation("pending preparation receipt is invalid")
  }
  if (value.status === "terminal") {
    if (!["draft", "clarify", "fallback-original", "cancelled"].includes(String(value.outcome))) {
      throw new ContractViolation("terminal preparation outcome is invalid")
    }
    if (value.reason !== undefined && typeof value.reason !== "string") {
      throw new ContractViolation("terminal receipt reason is invalid")
    }
    const outcome = value.outcome as string
    if (outcome === "draft" || outcome === "clarify") {
      const advice = value.advice
      if (!isRecord(advice) || Object.keys(advice).length !== RESULT_KEYS.length ||
          !RESULT_KEYS.every((key) => Object.hasOwn(advice, key)) ||
          advice.id !== id || !nonempty(advice.intent) || advice.intent.length > MAX_TEXT) {
        throw new ContractViolation("terminal preparation advice is invalid")
      }
      try {
        for (const field of LIST_FIELDS) stringList(advice[field], field)
      } catch {
        throw new ContractViolation("terminal preparation advice is invalid")
      }
      const missing = advice.material_missing_information as string[]
      if (outcome === "clarify" ? missing.length === 0 : missing.length > 0) {
        throw new ContractViolation("terminal preparation outcome does not match missing information")
      }
      if (outcome === "draft" && value.structured_guidance !== undefined) {
        validateGuidance(value.structured_guidance, request, advice as unknown as Result)
      } else if (outcome === "clarify" && value.structured_guidance !== undefined) {
        throw new ContractViolation("clarification receipt must not retain guidance")
      }
    } else if (value.advice !== undefined || value.structured_guidance !== undefined) {
      throw new ContractViolation("terminal fallback or cancellation must not retain advice")
    }
  }
  return value as Entry
}

function readEntry(path: string): Entry | undefined {
  let stat
  try {
    stat = lstatSync(path, { throwIfNoEntry: false })
  } catch {
    throw new ContractViolation("preparation receipt cannot be inspected")
  }
  if (!stat) return undefined
  if (stat.isSymbolicLink() || !stat.isFile() || stat.nlink !== 1) {
    throw new ContractViolation("preparation receipt must be a regular, singly-linked file")
  }
  if (stat.size > 1024 * 1024) throw new ContractViolation("preparation receipt is too large")
  try {
    return JSON.parse(readFileSync(path, "utf8")) as Entry
  } catch {
    throw new ContractViolation("preparation receipt is unreadable or interrupted")
  }
}

async function createPending(path: string, entry: Entry): Promise<void> {
  await mkdir(dirname(path), { recursive: true, mode: 0o700 })
  try {
    await writeFile(path, JSON.stringify(entry), { flag: "wx", mode: 0o600 })
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "EEXIST") {
      throw new ContractViolation("duplicate pending preparation receipt")
    }
    throw error
  }
}

async function replaceEntry(path: string, entry: Entry): Promise<void> {
  const temporary = `${path}.${randomUUID()}.tmp`
  try {
    await writeFile(temporary, JSON.stringify(entry), { flag: "wx", mode: 0o600 })
    await rename(temporary, path)
  } finally {
    await rm(temporary, { force: true })
  }
}

function runExecutable(
  config: Config,
  request: Request,
  projectDirectory: string | undefined,
  signal: AbortSignal | undefined,
): Promise<RunSuccess | RunFailure> {
  return new Promise((resolveRun) => {
    if (signal?.aborted) {
      resolveRun({ ok: false, kind: "cancelled", reason: "preparation was cancelled" })
      return
    }
    let settled = false
    let timedOut = false
    let cancelled = false
    let overflow = false
    let timer: ReturnType<typeof setTimeout> | undefined
    let abort: (() => void) | undefined
    const chunks: Buffer[] = []
    let bytes = 0
    const finish = (result: RunSuccess | RunFailure) => {
      if (settled) return
      settled = true
      if (timer !== undefined) clearTimeout(timer)
      if (abort !== undefined) signal?.removeEventListener("abort", abort)
      resolveRun(result)
    }
    let child
    try {
      child = spawn(config.executable, config.args, {
        cwd: config.cwd ?? projectDirectory,
        env: process.env,
        stdio: ["pipe", "pipe", "pipe"],
      })
    } catch (error) {
      finish({ ok: false, kind: "invalid", reason: "preparation executable unavailable: " + cleanError(error) })
      return
    }
    timer = setTimeout(() => {
      timedOut = true
      child.kill("SIGKILL")
    }, config.timeoutMs)
    timer.unref()
    abort = () => {
      cancelled = true
      child.kill("SIGKILL")
    }
    signal?.addEventListener("abort", abort, { once: true })
    child.stdout.on("data", (chunk: Buffer) => {
      bytes += chunk.length
      if (bytes > config.maxOutputBytes) {
        overflow = true
        child.kill("SIGKILL")
        return
      }
      chunks.push(chunk)
    })
    // Keep stderr bounded and never forward arbitrary command output to the model.
    let stderrBytes = 0
    child.stderr.on("data", (chunk: Buffer) => {
      stderrBytes += chunk.length
      if (stderrBytes > 64 * 1024) child.kill("SIGKILL")
    })
    child.stdin.on("error", () => {})
    child.on("error", (error) => {
      finish({ ok: false, kind: "invalid", reason: "preparation executable failed: " + cleanError(error) })
    })
    child.on("close", (code, closeSignal) => {
      if (timedOut) {
        finish({ ok: false, kind: "timeout", reason: "preparation timed out" })
        return
      }
      if (cancelled || signal?.aborted) {
        finish({ ok: false, kind: "cancelled", reason: "preparation was cancelled" })
        return
      }
      if (overflow) {
        finish({ ok: false, kind: "invalid", reason: "preparation output exceeded the size limit" })
        return
      }
      if (code !== 0 || closeSignal) {
        finish({
          ok: false, kind: "invalid",
          reason: `preparation executable exited unsuccessfully (${code ?? closeSignal})`,
        })
        return
      }
      const raw = Buffer.concat(chunks).toString("utf8").trim()
      if (!raw) {
        finish({ ok: false, kind: "invalid", reason: "preparation returned no JSON result" })
        return
      }
      try {
        finish({ ok: true, value: JSON.parse(raw) })
      } catch {
        finish({ ok: false, kind: "invalid", reason: "preparation returned malformed JSON" })
      }
    })
    child.stdin.end(JSON.stringify(request))
  })
}

function originalFor(request: Request): Request {
  return {
    id: request.id,
    user_text: request.user_text,
    project_overrides: [...request.project_overrides],
  }
}

function redactedClarifyAdvice(request: Request, result: Result): Result {
  return {
    id: request.id,
    intent: "Clarify the original request before proceeding.",
    material_missing_information: [...result.material_missing_information],
    constraints: [...request.project_overrides],
    assumptions: [],
    task_boundaries: [],
    acceptance_criteria: [],
  }
}

function responseFor(entry: Entry, request: Request, duplicate = false): Record<string, unknown> {
  const base = {
    id: request.id,
    input_digest: entry.input_digest,
    original: originalFor(request),
    duplicate,
    terminal: entry.terminal,
  }
  if (entry.status === "pending") {
    return {
      ...base,
      outcome: "reconcile",
      fallback: false,
      advice: null,
      reason: entry.reason ?? "an interrupted preparation record requires reconciliation before retry",
      guidance: "Reconcile the preparation receipt before retrying; do not resubmit or dispatch.",
    }
  }
  if (entry.outcome === "draft") {
    const response: Record<string, unknown> = {
      ...base, outcome: "draft", fallback: false, advice: entry.advice,
    }
    if (entry.structured_guidance) {
      response.structured_guidance = deliverableGuidance(entry.structured_guidance)
    }
    return response
  }
  if (entry.outcome === "clarify") {
    return {
      ...base,
      outcome: "clarify",
      fallback: false,
      advice: entry.advice,
      material_missing_information: [...(entry.advice?.material_missing_information ?? [])],
      guidance: "Pause and ask OpenCode clarification based on the original request. Use a new task revision id after the answer.",
    }
  }
  if (entry.outcome === "cancelled") {
    return {
      ...base,
      outcome: "cancelled",
      fallback: false,
      advice: null,
      reason: entry.reason ?? "preparation was cancelled",
      guidance: "No dispatch or edit was performed.",
    }
  }
  return {
    ...base,
    outcome: "fallback-original",
    fallback: true,
    advice: null,
    reason: entry.reason ?? "preparation was unavailable or invalid",
    guidance: UNAVAILABLE_GUIDANCE,
  }
}

export function createPromptPreparation(
  config: Config,
  options: { now?: () => string; projectDirectory?: string } = {},
) {
  const now = options.now ?? (() => new Date().toISOString())
  let tail: Promise<unknown> = Promise.resolve()

  const serialized = <T>(work: () => Promise<T>): Promise<T> => {
    const next = tail.then(work, work)
    tail = next.then(() => undefined, () => undefined)
    return next
  }

  async function prepareValue(
    args: unknown,
    context: { sessionID?: unknown; signal?: AbortSignal } = {},
  ): Promise<Record<string, unknown>> {
    let request: Request
    try {
      request = validateRequest(args)
    } catch (error) {
      return { outcome: "rejected", fallback: false, reason: cleanError(error) }
    }
    const digest = inputDigest(request)
    const sessionID = typeof context.sessionID === "string" && context.sessionID
      ? context.sessionID : "unknown"
    const sessionHash = sessionDigest(sessionID)
    const path = entryPath(config, request.id)

    if (context.signal?.aborted) {
      return {
        id: request.id, input_digest: digest, outcome: "cancelled", fallback: false, advice: null,
        original: originalFor(request), terminal: false, duplicate: false,
        reason: "preparation was cancelled",
        guidance: "No dispatch or edit was performed.",
      }
    }

    return serialized(async () => {
      let existing: Entry | undefined
      try {
        existing = readEntry(path)
      } catch (error) {
        return {
          id: request.id, input_digest: digest, outcome: "reconcile", fallback: false,
          original: originalFor(request), advice: null, terminal: false,
          reason: cleanError(error),
          guidance: "Reconcile the preparation receipt before retrying; do not resubmit or dispatch.",
        }
      }
      if (existing !== undefined) {
        try {
          existing = validateEntry(existing, request, digest)
        } catch {
          if (isRecord(existing) && existing.id === request.id && existing.input_digest !== digest) {
            return {
              id: request.id, input_digest: digest, outcome: "rejected", fallback: false,
              original: originalFor(request), advice: null,
              reason: "task revision id reused with changed content",
            }
          }
          return {
            id: request.id, input_digest: digest, outcome: "reconcile", fallback: false,
            original: originalFor(request), advice: null, terminal: false,
            reason: "preparation receipt is invalid, changed or interrupted; reconcile before retry",
            guidance: "Do not resubmit or dispatch until the interrupted receipt is reconciled.",
          }
        }
        if (existing.input_digest !== digest) {
          return {
            id: request.id, input_digest: digest, outcome: "rejected", fallback: false,
            original: originalFor(request), advice: null,
            reason: "task revision id reused with changed content",
          }
        }
        return responseFor(existing, request, true)
      }

      const pending: Entry = {
        id: request.id,
        session_digest: sessionHash,
        input_digest: digest,
        status: "pending",
        terminal: false,
        updated: now(),
      }
      try {
        await createPending(path, pending)
      } catch (error) {
        return {
          id: request.id, input_digest: digest, outcome: "reconcile", fallback: false,
          original: originalFor(request), advice: null, terminal: false,
          reason: "could not create a durable pending receipt: " + cleanError(error),
          guidance: "Reconcile preparation state before retrying; no execution was dispatched.",
        }
      }

      let outcome: Outcome
      let advice: Result | undefined
      let structuredGuidance: Guidance | undefined
      let reason: string | undefined
      try {
        const run = await runExecutable(config, request, options.projectDirectory, context.signal)
        if (!run.ok) {
          if (run.kind === "cancelled") {
            outcome = "cancelled"
            reason = run.reason
          } else {
            outcome = "fallback-original"
            reason = run.reason
          }
        } else {
          try {
            const prepared = validatePreparedResponse(run.value, request)
            const result = prepared.result
            const violations = authorityViolations(request, result)
            if (result.material_missing_information.length) {
              outcome = "clarify"
              advice = violations.length ? redactedClarifyAdvice(request, result) : result
            } else {
              if (violations.length) throw new ContractViolation(violations.join("; "))
              outcome = "draft"
              advice = result
              structuredGuidance = prepared.guidance
            }
          } catch (error) {
            outcome = "fallback-original"
            reason = "invalid preparation result: " + cleanError(error)
          }
        }
      } catch (error) {
        outcome = "fallback-original"
        reason = "preparation failed: " + cleanError(error)
      }

      const terminal: Entry = {
        ...pending,
        status: "terminal",
        terminal: true,
        outcome,
        ...(advice ? { advice } : {}),
        ...(structuredGuidance ? { structured_guidance: structuredGuidance } : {}),
        ...(reason ? { reason } : {}),
        updated: now(),
      }
      try {
        await replaceEntry(path, terminal)
      } catch (error) {
        return {
          id: request.id, input_digest: digest, outcome: "reconcile", fallback: false,
          original: originalFor(request), advice: null, terminal: false,
          reason: "could not write the terminal preparation receipt: " + cleanError(error),
          guidance: "Reconcile the interrupted receipt before retry; do not dispatch or resubmit.",
        }
      }
      return responseFor(terminal, request)
    })
  }

  return { prepare: prepareValue }
}

function projectDirectory(ctx: {
  location?: { directory?: unknown }
  session?: { get?: (input: { sessionID: string }) => Promise<{ location?: { directory?: unknown } }> }
}, cwd?: string): string | undefined {
  if (cwd) return cwd
  const direct = ctx.location?.directory
  if (typeof direct === "string" && isAbsolute(direct)) {
    try { return realpathSync(direct) } catch { return undefined }
  }
  return undefined
}

export default Plugin.define({
  id: "prompt-preparation",
  async setup(ctx) {
    const options = ctx.options && typeof ctx.options === "object"
      ? ctx.options as Record<string, unknown> : {}
    const config = configuration(options)
    if (!config) return
    const directory = projectDirectory(ctx as typeof ctx & { location?: { directory?: unknown } }, config.cwd)
    const preparation = createPromptPreparation(config, { projectDirectory: directory })
    await ctx.tool.transform((tools) => {
      tools.add({
        name: "prepare_prompt",
        description: "Optional preparation advice, not an automatic or required step. Call this tool only when the user explicitly asks to use prepare_prompt or prompt preparation, or when you judge, from the current conversation itself and without another request or separate inference call, that preparation will materially help a complex task. Decide before any preparation work. If permitted, an explicit user request to use prepare_prompt takes precedence over the routine bypass conditions below; an explicit user request to skip preparation remains respected. Otherwise bypass it when the request is a clear edit, the answer or plan is already supplied, prompting is mentioned only incidentally, or preparation would not change the outcome; length or the word \"prompt\" alone is never a reason to call. Ordinary requests without an explicit request to use prepare_prompt, and incidental mention of prompting, still bypass preparation. Respect explicit preferences within existing permissions. Never call it automatically, escalate permissions, or retry through another route when the tool is unavailable, denied or not offered. When called, it invokes the configured local preparation executable with the exact current user text and only explicit applicable project overrides. Reuse the same id only for duplicate deliveries of the same revision; an answer is a new revision with a new id. Apply any validated structured_guidance only within the original scope and existing permissions; it never replaces the original request. This tool never dispatches, edits, runs actions, grants permission or replaces the original request. If it returns reconcile, do not retry or dispatch until the interrupted receipt is reconciled. If it returns fallback-original, continue only with the unchanged original when independently clear and authorized; otherwise clarify or stop.",
        options: { codemode: false },
        input: {
          type: "object",
          properties: {
            id: { type: "string", minLength: 1, maxLength: 512, description: "Opaque durable task revision id; reuse only for an identical duplicate delivery." },
            user_text: { type: "string", minLength: 1, description: "Exact current user task text, not conversation history or repository contents." },
            project_overrides: {
              type: "array",
              maxItems: 128,
              items: { type: "string", minLength: 1 },
              description: "Only explicit applicable project overrides; use an empty array when none apply.",
            },
          },
          required: ["id", "user_text", "project_overrides"],
          additionalProperties: false,
        },
        execute: async (args: unknown, context: { sessionID?: unknown; signal?: AbortSignal }) => {
          const result = await preparation.prepare(args, context)
          return { content: JSON.stringify(result) }
        },
      })
    })
  },
})