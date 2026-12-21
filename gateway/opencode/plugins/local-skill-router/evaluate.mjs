#!/usr/bin/env node
// Compare skill selection and optionally score externally observed task results.
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { performance } from 'node:perf_hooks'
import { buildIndex, candidates, compatible, select } from './selector.mjs'

const root = fileURLToPath(new URL('../../upstream-skills/', import.meta.url))
const index = buildIndex(root, JSON.parse(readFileSync(root + 'catalog.json', 'utf8')))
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
const args = process.argv.slice(2)
const heldOut = args.includes('--held-out')
const cases = heldOut ? heldOutCases : defaultCases
if (heldOut) {
  const eligibleIds = new Set(index.map(entry => entry.id))
  for (const { query, required } of cases) {
    for (const id of required) {
      if (!eligibleIds.has(id)) throw new Error(`Unknown or ineligible held-out skill ID ${id} for query: ${query}`)
    }
    if (new Set(required).size !== required.length) throw new Error(`Duplicate held-out skill IDs for query: ${query}`)
  }
}
const resultArg = args.indexOf('--task-results')
let taskResults = null
if (resultArg !== -1) {
  const path = args[resultArg + 1]
  if (!heldOut || !path || path.startsWith('--') || resultArg !== args.lastIndexOf('--task-results')) {
    throw new Error('Use --task-results <file> once with --held-out')
  }
  taskResults = loadTaskResults(path)
}

function taskKey(query, selected) { return JSON.stringify([query, selected]) }

function loadTaskResults(path) {
  const records = JSON.parse(readFileSync(path, 'utf8'))
  if (!Array.isArray(records)) throw new Error('Expected a JSON array of task results')
  const results = new Map()
  for (const [i, record] of records.entries()) {
    const { query, selected, success, evidence } = record || {}
    if (!cases.some(example => example.query === query)) throw new Error(`Unknown held-out query in task result ${i + 1}`)
    if (!Array.isArray(selected) || !selected.every(id => typeof id === 'string' && /^[a-z0-9][a-z0-9-]{0,63}$/.test(id)) ||
        new Set(selected).size !== selected.length || typeof success !== 'boolean' || typeof evidence !== 'string' || !evidence.trim()) {
      throw new Error(`Invalid task result ${i + 1}: expected unique selected IDs, boolean success, and an evidence reference`)
    }
    const key = taskKey(query, selected)
    if (results.has(key)) throw new Error(`Duplicate task result ${i + 1}: ${key}`)
    results.set(key, { success, evidence })
  }
  return results
}
const fixture = args.includes('--fixture')
const endpoint = process.env.OPENCODE_SKILL_CLASSIFIER_URL || 'http://127.0.0.1:11434/v1/systemone'
let bytes = 0, totalMs = 0, classifierFailures = 0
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
  const chosen = await select(example.query, shortlist, endpoint, fetcher)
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
      const key = taskKey(row.query, row[field])
      const result = taskResults.get(key) ?? null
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
  return summary
}
const verifiedTaskSuccess = taskResults ? reportTaskSuccess() : null
console.log(JSON.stringify({
  mode: fixture ? 'oracle fixture' : 'local Strands',
  ...(heldOut ? { dataset: 'synthetic held-out' } : {}),
  cases: cases.length,
  selector: report(totals),
  trigger_baseline: report(baseline),
  skill_router_top_one: compareRanker ? { ...report(ranker), elapsed_ms: Math.round(rankerMs) } : null,
  detail,
  classifier_payload_bytes: bytes,
  classifier_failures: classifierFailures,
  elapsed_ms: Math.round(totalMs),
  verified_task_success: verifiedTaskSuccess,
  note: (taskResults ? 'Task success uses supplied execution evidence only; no task was executed by this evaluator.' : 'Labeled selection only; no task was executed.') +
    ' Baseline uses the highest-weight literal trigger as a proxy for the prior classifier choice.' +
    (heldOut && fixture ? ' The oracle fixture uses the labels to answer shortlisted questions; it does not measure Strands classifier quality.' : ''),
}, null, 2))
