#!/usr/bin/env node
// Compare skill selection and optionally score externally observed task results.
import { readFileSync, existsSync, mkdirSync, writeFileSync, rmSync, realpathSync } from 'node:fs'
import { join, resolve, dirname, relative, isAbsolute } from 'node:path'
import { fileURLToPath } from 'node:url'
import { createHash } from 'node:crypto'
import { performance } from 'node:perf_hooks'
import { buildIndex, candidates, compatible, selectWithStatus } from './selector.mjs'

const args = process.argv.slice(2)
function optionValue(name) {
  const found = args.filter(arg => arg === name)
  if (found.length > 1) throw new Error(`Use ${name} once`)
  if (!found.length) return null
  const value = args[args.indexOf(name) + 1]
  if (!value || value.startsWith('--')) throw new Error(`${name} requires a value`)
  return value
}
function sha256(data) {
  return createHash('sha256').update(data).digest('hex')
}
function nonEmptyText(value) {
  return typeof value === 'string' && value.trim().length > 0
}
function objectFields(value, required, optional = []) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const keys = Object.keys(value)
  return required.every(key => keys.includes(key)) &&
    keys.every(key => required.includes(key) || optional.includes(key))
}
const CHECK_STATUSES = new Set(['passed', 'failed', 'timeout', 'error'])
function verifiedChecks(checks, label) {
  if (!Array.isArray(checks) || !checks.length) throw new Error(`${label}: expected at least one acceptance check`)
  const seen = new Set()
  let success = true
  for (const [index, check] of checks.entries()) {
    const where = `${label}/checks/${index}`
    if (!objectFields(check, ['id', 'status', 'exit_code', 'timed_out', 'error'])) {
      throw new Error(`${where}: invalid fields`)
    }
    if (!nonEmptyText(check.id) || seen.has(check.id)) {
      throw new Error(`${where}: expected a unique criterion id`)
    }
    seen.add(check.id)
    if (!CHECK_STATUSES.has(check.status)) throw new Error(`${where}: invalid status`)
    if (!Number.isInteger(check.exit_code) || check.exit_code < -255 || check.exit_code > 255) {
      throw new Error(`${where}: expected an integer exit code`)
    }
    if (typeof check.timed_out !== 'boolean') throw new Error(`${where}: timed_out must be a boolean`)
    if (!(check.error === null || nonEmptyText(check.error))) {
      throw new Error(`${where}: error must be null or non-empty text`)
    }
    let valid
    if (check.status === 'passed') {
      valid = check.exit_code === 0 && !check.timed_out && check.error === null
    } else if (check.status === 'failed') {
      valid = check.exit_code !== 0 && !check.timed_out && check.error === null
    } else if (check.status === 'timeout') {
      valid = check.timed_out && check.error === null
    } else {
      valid = !check.timed_out && check.error !== null
    }
    if (!valid) throw new Error(`${where}: status does not match the check result`)
    success = success && check.status === 'passed'
  }
  return success
}
const catalogArg = optionValue('--catalog')
const root = catalogArg ? resolve(catalogArg) : fileURLToPath(new URL('../../upstream-skills/', import.meta.url))
const catalogBytes = readFileSync(join(root, 'catalog.json'))
const catalog = JSON.parse(catalogBytes.toString('utf8'))
const index = buildIndex(root, catalog)
const defaultCases = [
  { query: 'Reproduce this bug and audit missing tests', required: ['bug-reproduction-brief', 'test-gap-audit'] },
  { query: 'Create a technical specification and implementation plan', required: ['create-specification', 'create-implementation-plan'] },
  { query: 'Build a Dockerfile and review this diff', required: ['docker-expert', 'code-review'] },
  { query: 'What time is it?', required: [] },
]
// Synthetic requests labeled for workflow relevance, not task outcomes.
const heldOutCases = [
  { query: 'Inspect the patch for regressions and leave review comments on the changed lines.', required: ['code-review'] },
  { query: 'Find gaps in the test suite around empty inputs and retries; report them without changing code.', required: ['test-gap-audit'] },
  { query: 'Write a specification for bulk exports covering limits and acceptance criteria, then break the implementation into sequenced milestones.', required: ['create-specification', 'create-implementation-plan'] },
  { query: 'Package the worker in a multi-stage container image, and review the existing patch for correctness before merge.', required: ['docker-expert', 'code-review'] },
  { query: 'Convert 90 minutes to hours.', required: [] },
  { query: 'Alphabetize these three labels without acting on them: Dockerfile, code review, technical specification.', required: [] },
]
const heldOut = args.includes('--held-out')
function loadCases(path) {
  const rows = JSON.parse(readFileSync(path, 'utf8'))
  if (!Array.isArray(rows) || !rows.length) throw new Error('Expected a nonempty JSON array of cases')
  const queries = new Set()
  const scenarioStages = new Map()
  return rows.map((row, i) => {
    if (!row || typeof row.query !== 'string' || !row.query.trim() || !Array.isArray(row.required) ||
        !row.required.every(id => typeof id === 'string')) {
      throw new Error(`Invalid case ${i + 1}: expected a query and required skill IDs`)
    }
    if (queries.has(row.query)) throw new Error(`Duplicate case query at case ${i + 1}`)
    queries.add(row.query)
    const stage = row.stage
    const scenario = row.scenario_id
    if (stage !== undefined && (typeof stage !== 'string' || !stage.trim())) {
      throw new Error(`Invalid case ${i + 1}: stage must be a non-empty string`)
    }
    if (scenario !== undefined && (typeof scenario !== 'string' || !scenario.trim())) {
      throw new Error(`Invalid case ${i + 1}: scenario_id must be a non-empty string`)
    }
    if (scenario !== undefined) {
      if (stage === undefined) throw new Error(`Invalid case ${i + 1}: scenario_id requires a non-empty stage`)
      const stages = scenarioStages.get(scenario) ?? new Set()
      if (stages.has(stage)) throw new Error(`Duplicate stage "${stage}" for scenario "${scenario}" at case ${i + 1}`)
      stages.add(stage)
      scenarioStages.set(scenario, stages)
    }
    return {
      query: row.query,
      required: row.required,
      ...(stage === undefined ? {} : { stage }),
      ...(scenario === undefined ? {} : { scenario_id: scenario }),
    }
  })
}
const casesPath = optionValue('--cases')
const exportDir = optionValue('--export')
const protocolPath = optionValue('--task-protocol')
if (casesPath && !heldOut) throw new Error('Use --cases with --held-out')
if (protocolPath && !heldOut) throw new Error('Use --task-protocol with --held-out')
const taskProtocol = protocolPath
  ? (() => { const bytes = readFileSync(resolve(protocolPath)); return { bytes, sha256: sha256(bytes) } })()
  : null
const cases = casesPath ? loadCases(casesPath) : heldOut ? heldOutCases : defaultCases
if (heldOut) {
  const eligibleIds = new Set(index.map(entry => entry.id))
  const catalogById = new Map(catalog.filter(entry => entry && typeof entry.id === 'string').map(entry => [entry.id, entry]))
  for (const { query, required } of cases) {
    for (const id of required) {
      if (!eligibleIds.has(id)) {
        const entry = catalogById.get(id)
        const status = entry?.hidden === true ? 'hidden' : entry?.approved === false ? 'unapproved' : 'ineligible'
        throw new Error(`Unknown or ${status} held-out skill ID ${id} for query: ${query}`)
      }
    }
    if (new Set(required).size !== required.length) throw new Error(`Duplicate held-out skill IDs for query: ${query}`)
  }
}
const resultArg = args.indexOf('--task-results')
let taskResults = null
let taskResultsPath = null
let taskResultsBytes = null
const evidenceArtifacts = new Map()
if (resultArg !== -1) {
  const path = args[resultArg + 1]
  if (!heldOut || !path || path.startsWith('--') || resultArg !== args.lastIndexOf('--task-results')) {
    throw new Error('Use --task-results <file> once with --held-out')
  }
  taskResultsPath = resolve(path)
  taskResults = loadTaskResults(path)
}

function taskKey(query, selected) { return JSON.stringify([query, selected]) }

function loadTaskResults(path) {
  const bytes = readFileSync(path)
  const records = JSON.parse(bytes.toString('utf8'))
  if (!Array.isArray(records)) throw new Error('Expected a JSON array of task results')
  const results = new Map()
  let base
  try { base = realpathSync(dirname(resolve(path))) } catch { throw new Error('Task results directory is unreadable') }
  for (const [i, record] of records.entries()) {
    const { query, selected, success, evidence } = record || {}
    if (!cases.some(example => example.query === query)) throw new Error(`Unknown held-out query in task result ${i + 1}`)
    if (!Array.isArray(selected) || !selected.every(id => typeof id === 'string' && /^[a-z0-9][a-z0-9-]{0,63}$/.test(id)) ||
        new Set(selected).size !== selected.length || typeof success !== 'boolean') {
      throw new Error(`Invalid task result ${i + 1}: expected unique selected IDs, boolean success, and an evidence reference`)
    }
    let stored
    if (nonEmptyText(evidence)) {
      stored = { success, evidence }
    } else if (objectFields(evidence, ['path', 'sha256']) && nonEmptyText(evidence.path) &&
               typeof evidence.sha256 === 'string' && /^[0-9a-f]{64}$/.test(evidence.sha256)) {
      if (!taskProtocol) throw new Error('Verified task evidence requires --task-protocol')
      if (isAbsolute(evidence.path) || evidence.path.split(/[\\/]/).includes('..')) {
        throw new Error(`Task result ${i + 1}: evidence path must stay inside the results directory`)
      }
      let source
      let data
      try { source = realpathSync(resolve(base, evidence.path)) } catch { throw new Error(`Task result ${i + 1}: unreadable evidence file`) }
      const rel = relative(base, source)
      if (!rel || rel.startsWith('..') || isAbsolute(rel)) {
        throw new Error(`Task result ${i + 1}: evidence path must stay inside the results directory`)
      }
      try { data = readFileSync(source) } catch { throw new Error(`Task result ${i + 1}: unreadable evidence file`) }
      if (sha256(data) !== evidence.sha256) throw new Error(`Task result ${i + 1}: evidence SHA-256 mismatch`)
      let verified
      try { verified = JSON.parse(data.toString('utf8')) } catch { throw new Error(`Task result ${i + 1}: invalid verification JSON`) }
      const label = `Task result ${i + 1} evidence`
      if (!objectFields(verified, ['version', 'query', 'selected', 'protocol_sha256', 'checks'], ['evidence_kind'])) {
        throw new Error(`${label}: invalid verification record`)
      }
      if (!Number.isInteger(verified.version) || verified.version !== 1) {
        throw new Error(`${label}: unsupported verification version`)
      }
      if (verified.query !== query || !Array.isArray(verified.selected) ||
          verified.selected.length !== selected.length ||
          verified.selected.some((id, position) => id !== selected[position])) {
        throw new Error(`${label}: verification record does not match the task selection`)
      }
      if (verified.protocol_sha256 !== taskProtocol.sha256) {
        throw new Error(`${label}: verification record does not match the pinned task protocol`)
      }
      if ('evidence_kind' in verified && !nonEmptyText(verified.evidence_kind)) {
        throw new Error(`${label}: evidence_kind must be non-empty text`)
      }
      if (verifiedChecks(verified.checks, label) !== success) {
        throw new Error(`${label}: declared success does not match the evidence`)
      }
      evidenceArtifacts.set(evidence.sha256, data)
      stored = { success, evidence: evidence.path, evidence_sha256: evidence.sha256, verified: true }
    } else {
      throw new Error(`Invalid task result ${i + 1}: expected unique selected IDs, boolean success, and an evidence reference`)
    }
    const key = taskKey(query, selected)
    if (results.has(key)) throw new Error(`Duplicate task result ${i + 1}: ${key}`)
    results.set(key, stored)
  }
  taskResultsBytes = bytes
  return results
}
const fixture = args.includes('--fixture')
const endpoint = process.env.OPENCODE_SKILL_CLASSIFIER_URL || 'http://127.0.0.1:11434/v1/systemone'
let bytes = 0, totalMs = 0, classifierFailures = 0
const selectorAvailability = new Map()
const totals = { required: 0, selected: 0, correct: 0, exact: 0, compatible: 0 }
const baseline = { required: 0, selected: 0, correct: 0, exact: 0, compatible: 0 }
const compareRanker = args.includes('--skill-router')
const ranker = { ...baseline }
let rankerMs = 0
const detail = []
function count(target, required, chosen) {
  target.required += required.length; target.selected += chosen.length
  target.correct += chosen.filter(id => required.includes(id)).length
  if (chosen.length === required.length && required.every(id => chosen.includes(id))) target.exact++
  if (compatible(chosen, index).length === chosen.length) target.compatible++
}
for (const example of cases) {
  const shortlist = candidates(index, example.query)
  const fetcher = async (url, opts) => {
    bytes += Buffer.byteLength(opts.body)
    if (!fixture) {
      try { const response = await fetch(url, opts); if (!response.ok) classifierFailures++; return response }
      catch (error) { classifierFailures++; throw error }
    }
    const request = JSON.parse(opts.body)
    return { ok: true, json: async () => ({ answers: Object.fromEntries(Object.entries(request.questions).map(([key, question]) => [key, { choice: example.required.some(id => question.instructions.includes(`workflow ${id} directly`)) ? 'yes' : 'no' }])) }) }
  }
  const start = performance.now()
  const selection = await selectWithStatus(example.query, shortlist, endpoint, fetcher)
  const chosen = selection.skills
  selectorAvailability.set(example.query, selection.available)
  totalMs += performance.now() - start
  const previous = index.flatMap(entry => {
    const hits = entry.triggers.filter(trigger => (` ${example.query.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim()} `).includes(` ${trigger.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim()} `))
    return hits.length ? [{ id: entry.id, weight: Math.max(...hits.map(hit => hit.split(' ').length)) }] : []
  }).sort((a,b) => b.weight - a.weight).slice(0, 1).map(item => item.id)
  count(totals, example.required, chosen)
  count(baseline, example.required, previous)
  const row = { required: example.required, chosen, previous }
  if (heldOut) {
    const shortlistIds = shortlist.map(entry => entry.id)
    const requiredCount = example.required.length
    Object.assign(row, {
      query: example.query,
      class: requiredCount === 0 ? 'abstention' : requiredCount === 1 ? 'single' : 'compound',
      ...(example.stage === undefined ? {} : { stage: example.stage }),
      ...(example.scenario_id === undefined ? {} : { scenario_id: example.scenario_id }),
      selector_available: selection.available,
      shortlist: shortlistIds,
      shortlist_recall: requiredCount
        ? example.required.filter(id => shortlistIds.includes(id)).length / requiredCount
        : null,
    })
  }
  detail.push(row)
  if (compareRanker) {
    const began = performance.now()
    const response = await fetch('http://127.0.0.1:4417/rank', {
      method: 'POST', redirect: 'error', headers: { 'Content-Type': 'application/json' },
      signal: AbortSignal.timeout(60000), body: JSON.stringify({query: example.query}),
    })
    if (!response.ok) throw Error('Local SkillRouter ranking unavailable')
    const {ranked} = await response.json()
    const top = ranked.slice(0, 1).map(item => item.id)
    rankerMs += performance.now() - began
    count(ranker, example.required, top)
    row.ranker = top
  }
}
function report(t) { return { ...t, recall: t.required ? t.correct / t.required : null, precision: t.selected ? t.correct / t.selected : null, exact_set_rate: t.exact / cases.length, compatible_set_rate: t.compatible / cases.length } }

function reportTaskSuccess() {
  const strategies = { selector: 'chosen', trigger_baseline: 'previous', ...(compareRanker ? { skill_router_top_one: 'ranker' } : {}) }
  const matched = new Set()
  const summary = {}
  for (const [strategy, field] of Object.entries(strategies)) {
    let succeeded = 0, failed = 0
    for (const row of detail) {
      // An unavailable classifier call has no observed selection to run a task with.
      const observed = strategy !== 'selector' || selectorAvailability.get(row.query) !== false
      const key = taskKey(row.query, row[field])
      const result = observed ? (taskResults.get(key) ?? null) : null
      row.verified_task_success ??= {}
      row.verified_task_success[strategy] = result
      if (result) {
        matched.add(key)
        if (result.success) succeeded++
        else failed++
      }
    }
    const verified = succeeded + failed
    summary[strategy] = {
      verified, succeeded, failed, unknown: cases.length - verified,
      coverage: verified / cases.length,
      success_rate: verified ? succeeded / verified : null,
    }
  }
  for (const key of taskResults.keys()) {
    if (!matched.has(key)) throw new Error(`Task result does not match a current selection: ${key}`)
  }
  function paired(first, second, firstName, secondName) {
    let observed = 0, bothPassed = 0, bothFailed = 0, onlyFirst = 0, onlySecond = 0
    for (const row of detail) {
      const left = row.verified_task_success[first]
      const right = row.verified_task_success[second]
      if (!left || !right) continue
      observed++
      if (left.success && right.success) bothPassed++
      else if (!left.success && !right.success) bothFailed++
      else if (left.success) onlyFirst++
      else onlySecond++
    }
    return {
      observed,
      unknown: cases.length - observed,
      both_passed: bothPassed,
      both_failed: bothFailed,
      [`only_${firstName}_passed`]: onlyFirst,
      [`only_${secondName}_passed`]: onlySecond,
      [`${firstName}_minus_${secondName}_rate`]: observed ? (onlyFirst - onlySecond) / observed : null,
    }
  }
  const pairedSummary = {
    selector_vs_trigger_baseline: paired('selector', 'trigger_baseline', 'selector', 'trigger_baseline'),
    ...(compareRanker ? {
      selector_vs_skill_router_top_one: paired('selector', 'skill_router_top_one', 'selector', 'skill_router_top_one'),
    } : {}),
  }
  return { summary, paired: pairedSummary }
}
let verifiedTaskSuccess = null
let pairedVerifiedTaskSuccess = null
if (taskResults) {
  const taskReport = reportTaskSuccess()
  verifiedTaskSuccess = taskReport.summary
  pairedVerifiedTaskSuccess = taskReport.paired
}
function exportEvidence(destination, report, cases) {
  if (existsSync(destination)) throw new Error('Evidence export destination already exists')
  mkdirSync(destination, { recursive: true })
  try {
    mkdirSync(join(destination, 'inputs'))
    mkdirSync(join(destination, 'evidence'))
    const reportText = JSON.stringify(report, null, 2) + '\n'
    writeFileSync(join(destination, 'report.json'), reportText)
    const inputs = []
    const caseBytes = Buffer.from(JSON.stringify(cases, null, 2) + '\n')
    writeFileSync(join(destination, 'inputs/cases.json'), caseBytes)
    inputs.push({ name: 'cases', path: 'inputs/cases.json', sha256: sha256(caseBytes) })
    writeFileSync(join(destination, 'inputs/catalog.json'), catalogBytes)
    inputs.push({ name: 'catalog', path: 'inputs/catalog.json', sha256: sha256(catalogBytes) })
    if (taskResultsPath) {
      writeFileSync(join(destination, 'inputs/task-results.json'), taskResultsBytes)
      inputs.push({ name: 'task_results', path: 'inputs/task-results.json', sha256: sha256(taskResultsBytes) })
    }
    if (taskProtocol) {
      writeFileSync(join(destination, 'inputs/task-protocol'), taskProtocol.bytes)
      inputs.push({ name: 'task_protocol', path: 'inputs/task-protocol', sha256: taskProtocol.sha256 })
    }
    const queriesByDigest = new Map()
    for (const [key, value] of (taskResults ?? new Map()).entries()) {
      if (!value.evidence_sha256) continue
      const [query] = JSON.parse(key)
      const queries = queriesByDigest.get(value.evidence_sha256) ?? new Set()
      queries.add(query)
      queriesByDigest.set(value.evidence_sha256, queries)
    }
    const evidence = []
    for (const [digest, data] of [...evidenceArtifacts.entries()].sort(([left], [right]) => left.localeCompare(right))) {
      if (sha256(data) !== digest) throw new Error(`Evidence changed after verification: ${digest}`)
      const path = `evidence/${digest}.json`
      writeFileSync(join(destination, path), data)
      evidence.push({ path, sha256: digest, queries: [...(queriesByDigest.get(digest) ?? [])].sort() })
    }
    const index = {
      version: 1,
      evaluator: 'local-skill-router/evaluate.mjs',
      report: { path: 'report.json', sha256: sha256(Buffer.from(reportText)) },
      inputs: inputs.sort((left, right) => left.name.localeCompare(right.name)),
      evidence,
    }
    writeFileSync(join(destination, 'index.json'), JSON.stringify(index, null, 2) + '\n')
    return index
  } catch (error) {
    rmSync(destination, { recursive: true, force: true })
    throw error
  }
}
const sameSet = (left, right) => left.length === right.length && left.every(id => right.includes(id))
function stageChanges() {
  if (!heldOut) return []
  const rows = new Map(detail.map(row => [row.query, row]))
  const scenarios = new Map()
  for (const example of cases) {
    if (!example.scenario_id) continue
    const group = scenarios.get(example.scenario_id) ?? []
    group.push(example)
    scenarios.set(example.scenario_id, group)
  }
  const changes = []
  for (const [scenario_id, group] of [...scenarios].sort(([a], [b]) => a.localeCompare(b))) {
    group.sort((a, b) => a.stage.localeCompare(b.stage) || a.query.localeCompare(b.query))
    for (let i = 1; i < group.length; i++) {
      const previous = group[i - 1], current = group[i]
      const a = rows.get(previous.query), b = rows.get(current.query)
      changes.push({
        scenario_id,
        stages: [previous.stage, current.stage],
        queries: [previous.query, current.query],
        expected_changed: !sameSet(previous.required, current.required),
        selector_changed: !sameSet(a.chosen, b.chosen),
        trigger_baseline_changed: !sameSet(a.previous, b.previous),
        ...(compareRanker ? { skill_router_top_one_changed: !sameSet(a.ranker, b.ranker) } : {}),
      })
    }
  }
  return changes
}
const output = {
  mode: fixture ? 'oracle fixture' : 'local Strands',
  ...(heldOut ? { dataset: 'synthetic held-out' } : {}),
  cases: cases.length,
  selector: report(totals),
  trigger_baseline: report(baseline),
  skill_router_top_one: compareRanker ? { ...report(ranker), elapsed_ms: Math.round(rankerMs) } : null,
  ...(heldOut ? { stage_changes: stageChanges() } : {}),
  detail,
  classifier_payload_bytes: bytes,
  classifier_failures: classifierFailures,
  elapsed_ms: Math.round(totalMs),
  verified_task_success: verifiedTaskSuccess,
  paired_verified_task_success: pairedVerifiedTaskSuccess,
  note: (taskResults ? 'Task success uses supplied execution evidence only; no task was executed by this evaluator.' : 'Labeled selection only; no task was executed.') +
    ' Baseline uses the highest-weight literal trigger as a proxy for the prior classifier choice.' +
    (heldOut && fixture ? ' The oracle fixture uses the labels to answer shortlisted questions; it does not measure Strands classifier quality.' : ''),
}
if (exportDir) exportEvidence(resolve(exportDir), output, cases)
console.log(JSON.stringify(output, null, 2))
