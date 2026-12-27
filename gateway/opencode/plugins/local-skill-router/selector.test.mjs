import { test } from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { existsSync, mkdtempSync, mkdirSync, readFileSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { buildIndex, candidates, compatible, select, selectWithStatus } from './selector.mjs'

test('indexes approved local content and selects compatible workflows independently', async () => {
  const root = mkdtempSync(join(tmpdir(), 'skill-index-'))
  try {
    for (const [id, text] of [['alpha', 'inspect unusual database corruption'], ['beta', 'repair database corruption safely']]) {
      mkdirSync(join(root, id)); writeFileSync(join(root, id, 'SKILL.md'), text)
    }
    assert.deepEqual(buildIndex(root, [{ id: 'alpha', approved: false }, { id: 'beta', hidden: true }]), [])
    const index = buildIndex(root, [{ id: 'alpha' }, { id: 'beta' }, { id: 'alpha' }, { id: '../escape' }, { id: 'hidden' }])
    assert.deepEqual(index.map(x => x.id), ['alpha', 'beta'])
    const shortlist = candidates(index, 'investigate database corruption')
    assert.deepEqual(shortlist.map(x => x.id), ['alpha', 'beta'])
    let questions
    const fixture = async (_, req) => { assert.equal(req.redirect, 'error'); questions = JSON.parse(req.body).questions; return { ok: true, json: async () => ({ answers: { skill0: { choice: 'yes' }, skill1: { choice: 'yes' } } }) } }
    assert.deepEqual(await select('investigate database corruption', shortlist, 'http://127.0.0.1:9/v1/systemone', fixture), ['alpha', 'beta'])
    assert.equal(Object.keys(questions).length, 2)
    assert.deepEqual(await select('x', shortlist, 'https://example.com', fixture), [])
    assert.deepEqual(await select('x', shortlist, 'http://127.0.0.1:9', async () => { throw Error('offline') }), [])
    assert.deepEqual(await select('x', shortlist, 'http://127.0.0.1:9', async () => ({ ok: true, json: async () => ({ answers: { skill0: { choice: 'yes', abstain: true }, skill1: { choice: 'yes', low_confidence: true } } }) })), [])
    assert.deepEqual(candidates(index, 'hello'), [])
    assert.deepEqual(compatible(['alpha', 'alpha', 'beta', 'hidden'], [{ id: 'alpha', conflicts: ['beta'] }, { id: 'beta' }]), ['alpha'])
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test('distinguishes unavailable classifier calls from abstentions', async () => {
  const entries = [{ id: 'alpha', criteria: 'alpha workflow' }]
  const endpoint = 'http://127.0.0.1:9/v1/systemone'
  const respond = answer => async () => ({ ok: true, json: async () => ({ answers: { skill0: answer } }) })
  assert.deepEqual(await selectWithStatus('q', [], 'https://example.com'), { skills: [], available: true })
  assert.deepEqual(await selectWithStatus('q', entries, 'https://example.com', respond({ choice: 'yes' })), { skills: [], available: false })
  assert.deepEqual(await selectWithStatus('q', entries, endpoint, async () => ({ ok: false })), { skills: [], available: false })
  assert.deepEqual(await selectWithStatus('q', entries, endpoint, async () => { throw Error('offline') }), { skills: [], available: false })
  assert.deepEqual(await selectWithStatus('q', entries, endpoint, respond({ choice: 'no' })), { skills: [], available: true })
  assert.deepEqual(await selectWithStatus('q', entries, endpoint, respond({ choice: 'yes', abstain: true })), { skills: [], available: true })
  assert.deepEqual(await selectWithStatus('q', entries, endpoint, respond({ choice: 'yes', low_confidence: true })), { skills: [], available: true })
  assert.deepEqual(await selectWithStatus('q', entries, endpoint, respond({ choice: 'yes' })), { skills: ['alpha'], available: true })
})

const evaluator = fileURLToPath(new URL('./evaluate.mjs', import.meta.url))
function evaluate(args, fetchFixture = () => { throw Error('Unexpected fetch') }, oracle = true) {
  const preload = `data:text/javascript,${encodeURIComponent(`globalThis.fetch = ${fetchFixture}`)}`
  const result = spawnSync(process.execPath, ['--import', preload, evaluator, ...(oracle ? ['--fixture'] : []), ...args], {
    encoding: 'utf8',
    env: { ...process.env, OPENCODE_SKILL_CLASSIFIER_URL: 'http://127.0.0.1:9/v1/systemone' },
    timeout: 10000,
  })
  if (result.error) throw result.error
  return result
}

function runEvaluation(args, fetchFixture, oracle = true) {
  const result = evaluate(args, fetchFixture, oracle)
  assert.equal(result.status, 0, result.stderr)
  return JSON.parse(result.stdout)
}

test('evaluate CLI runs the synthetic held-out cases only when requested', () => {
  const defaults = runEvaluation([])
  assert.equal(defaults.cases, 4)
  assert.deepEqual(defaults.detail.map(row => row.required), [
    ['bug-reproduction-brief', 'test-gap-audit'],
    ['create-specification', 'create-implementation-plan'],
    ['docker-expert', 'code-review'],
    [],
  ])
  assert.ok(defaults.detail.every(row => !('shortlist_recall' in row)))

  const heldOut = runEvaluation(['--held-out'])
  assert.equal(heldOut.dataset, 'synthetic held-out')
  assert.equal(heldOut.mode, 'oracle fixture')
  assert.equal(heldOut.cases, heldOut.detail.length)
  assert.deepEqual(new Set(heldOut.detail.map(row => row.class)), new Set(['single', 'compound', 'abstention']))
  assert.equal(heldOut.classifier_failures, 0)
  assert.ok(heldOut.classifier_payload_bytes > 0)
  assert.equal(heldOut.skill_router_top_one, null)
  assert.equal(heldOut.verified_task_success, null)
  assert.match(heldOut.note, /no task was executed/)
  assert.match(heldOut.note, /does not measure Strands classifier quality/)
  for (const row of heldOut.detail) {
    assert.ok(row.query.length > 0)
    assert.ok(row.previous.length <= 1)
    const expectedInShortlist = row.shortlist.filter(id => row.required.includes(id))
    assert.ok(row.chosen.every(id => expectedInShortlist.includes(id)))
    assert.equal(row.shortlist_recall, row.required.length ? expectedInShortlist.length / row.required.length : null)
    if (row.class === 'abstention') assert.deepEqual(row.required, [])
    else if (row.class === 'compound') assert.ok(row.required.length > 1)
    else assert.equal(row.required.length, 1)
  }
  assert.equal(heldOut.trigger_baseline.selected, heldOut.detail.reduce((sum, row) => sum + row.previous.length, 0))
})

test('evaluate CLI exercises compound, hidden, unapproved and no-match fixture cases', () => {
  const root = mkdtempSync(join(tmpdir(), 'skill-eval-'))
  try {
    const catalog = [
      { id: 'alpha', triggers: ['database corruption', 'inspect database'] },
      { id: 'beta', triggers: ['database corruption', 'repair database'] },
      { id: 'hidden-skill', hidden: true, triggers: ['secret hidden workflow'] },
      { id: 'unapproved-skill', approved: false, triggers: ['proposed unapproved workflow'] },
    ]
    for (const [id, text] of [
      ['alpha', 'Inspect database corruption safely.'],
      ['beta', 'Repair database corruption quickly.'],
      ['hidden-skill', 'Run the secret hidden workflow.'],
      ['unapproved-skill', 'Run the proposed unapproved workflow.'],
    ]) {
      mkdirSync(join(root, id))
      writeFileSync(join(root, id, 'SKILL.md'), text)
    }
    writeFileSync(join(root, 'catalog.json'), JSON.stringify(catalog))
    const casesPath = join(root, 'cases.json')
    writeFileSync(casesPath, JSON.stringify([
      { query: 'Inspect database corruption and repair the corruption.', required: ['alpha', 'beta'] },
      { query: 'Run the secret hidden workflow.', required: [] },
      { query: 'Run the proposed unapproved workflow.', required: [] },
      { query: 'Convert ninety minutes to hours.', required: [] },
    ]))

    const report = runEvaluation(['--held-out', '--catalog', root, '--cases', casesPath])
    assert.equal(report.cases, 4)
    assert.deepEqual(report.detail.map(row => row.class), ['compound', 'abstention', 'abstention', 'abstention'])
    const [compound, hidden, unapproved, noMatch] = report.detail
    assert.deepEqual(compound.chosen, ['alpha', 'beta'])
    assert.deepEqual(compound.shortlist, ['alpha', 'beta'])
    for (const row of [hidden, unapproved, noMatch]) {
      assert.deepEqual(row.chosen, [])
      assert.deepEqual(row.shortlist, [])
    }
    assert.deepEqual(report.selector, {
      required: 2, selected: 2, correct: 2, exact: 4, compatible: 4,
      recall: 1, precision: 1, exact_set_rate: 1, compatible_set_rate: 1,
    })
    assert.deepEqual(report.trigger_baseline, {
      required: 2, selected: 1, correct: 1, exact: 3, compatible: 4,
      recall: 0.5, precision: 1, exact_set_rate: 0.75, compatible_set_rate: 1,
    })

    for (const [id, error] of [['hidden-skill', /hidden held-out skill ID hidden-skill/],
                               ['unapproved-skill', /unapproved held-out skill ID unapproved-skill/]]) {
      const invalid = join(root, `${id}.json`)
      writeFileSync(invalid, JSON.stringify([{ query: `Use ${id}.`, required: [id] }]))
      const result = evaluate(['--held-out', '--catalog', root, '--cases', invalid])
      assert.notEqual(result.status, 0)
      assert.match(result.stderr, error)
      assert.equal(result.stdout, '')
    }
    for (const args of [
      ['--held-out', '--catalog'],
      ['--held-out', '--catalog', root, '--catalog', root],
      ['--cases', casesPath],
    ]) {
      const result = evaluate(args)
      assert.notEqual(result.status, 0)
      assert.equal(result.stdout, '')
    }
    for (const [rows, error] of [
      [[], /nonempty JSON array/],
      [[{ query: 'q' }], /Invalid case/],
      [[{ query: 'q', required: [] }, { query: 'q', required: [] }], /Duplicate case query/],
    ]) {
      const invalid = join(root, 'invalid-cases.json')
      writeFileSync(invalid, JSON.stringify(rows))
      const result = evaluate(['--held-out', '--catalog', root, '--cases', invalid])
      assert.notEqual(result.status, 0)
      assert.match(result.stderr, error)
      assert.equal(result.stdout, '')
    }
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test('evaluate CLI reports ordered stage changes and validates scenario labels', () => {
  const root = mkdtempSync(join(tmpdir(), 'skill-stages-'))
  try {
    const catalog = [
      { id: 'alpha', triggers: ['inspect service logs'] },
      { id: 'beta', triggers: ['deploy the service'] },
    ]
    for (const [id, text] of [
      ['alpha', 'Inspect service logs for the failure.'],
      ['beta', 'Deploy the service to staging.'],
    ]) {
      mkdirSync(join(root, id))
      writeFileSync(join(root, id, 'SKILL.md'), text)
    }
    writeFileSync(join(root, 'catalog.json'), JSON.stringify(catalog))
    const casesPath = join(root, 'cases.json')
    const diagnosis = 'Inspect service logs for the failure.'
    const implementation = 'Deploy the service to staging.'
    writeFileSync(casesPath, JSON.stringify([
      { query: implementation, required: ['beta'], scenario_id: 'rollout', stage: 'implementation' },
      { query: diagnosis, required: ['alpha'], scenario_id: 'rollout', stage: 'diagnosis' },
    ]))

    const report = runEvaluation(['--held-out', '--catalog', root, '--cases', casesPath])
    assert.deepEqual(report.detail.map(row => [row.stage, row.scenario_id]), [
      ['implementation', 'rollout'],
      ['diagnosis', 'rollout'],
    ])
    assert.deepEqual(report.stage_changes, [{
      scenario_id: 'rollout',
      stages: ['diagnosis', 'implementation'],
      queries: [diagnosis, implementation],
      expected_changed: true,
      selector_changed: true,
      trigger_baseline_changed: true,
    }])

    for (const [rows, error] of [
      [[{ query: diagnosis, required: [], stage: ' ' }], /stage must be a non-empty string/],
      [[{ query: diagnosis, required: [], scenario_id: ' ', stage: 'diagnosis' }], /scenario_id must be a non-empty string/],
      [[{ query: diagnosis, required: [], scenario_id: 'rollout' }], /scenario_id requires a non-empty stage/],
      [[{ query: diagnosis, required: [], scenario_id: 'rollout', stage: 'diagnosis' },
        { query: implementation, required: [], scenario_id: 'rollout', stage: 'diagnosis' }], /Duplicate stage/],
    ]) {
      const invalid = join(root, 'invalid-stages.json')
      writeFileSync(invalid, JSON.stringify(rows))
      const result = evaluate(['--held-out', '--catalog', root, '--cases', invalid])
      assert.notEqual(result.status, 0)
      assert.match(result.stderr, error)
      assert.equal(result.stdout, '')
    }
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test('evaluate CLI joins task evidence by exact query and selection for every strategy', () => {
  const root = mkdtempSync(join(tmpdir(), 'skill-task-results-'))
  const path = join(root, 'results.json')
  const rank = async (url, opts) => {
    if (url !== 'http://127.0.0.1:4417/rank' || opts.redirect !== 'error') throw Error('Unexpected ranking request')
    return { ok: true, json: async () => ({ ranked: [{ id: 'code-review' }] }) }
  }
  try {
    const args = ['--held-out', '--skill-router']
    const selection = runEvaluation(args, rank)
    const row = selection.detail.find(row => row.class === 'abstention' && row.previous.length === 0)
    assert.ok(row)
    assert.deepEqual(row.chosen, [])
    assert.deepEqual(row.ranker, ['code-review'])

    // Test-only records model an observed pass and failure on distinct selections.
    const pass = { query: row.query, selected: [], success: true, evidence: 'test fixture: pass' }
    const fail = { query: row.query, selected: row.ranker, success: false, evidence: 'test fixture: fail' }
    writeFileSync(path, JSON.stringify([pass, fail]))
    const report = runEvaluation([...args, '--task-results', path], rank)
    const { selector, trigger_baseline, skill_router_top_one } = report.verified_task_success
    assert.deepEqual(selector, {
      verified: 1, succeeded: 1, failed: 0, unknown: report.cases - 1,
      coverage: 1 / report.cases, success_rate: 1,
    })
    assert.deepEqual(trigger_baseline, selector)
    assert.deepEqual(skill_router_top_one, { ...selector, succeeded: 0, failed: 1, success_rate: 0 })
    assert.deepEqual(report.detail.find(item => item.query === row.query).verified_task_success, {
      selector: { success: true, evidence: pass.evidence },
      trigger_baseline: { success: true, evidence: pass.evidence },
      skill_router_top_one: { success: false, evidence: fail.evidence },
    })
    assert.ok(report.detail.filter(item => item.query !== row.query).every(item =>
      Object.values(item.verified_task_success).every(result => result === null)))
    assert.deepEqual(report.selector, selection.selector)
    assert.deepEqual(report.trigger_baseline, selection.trigger_baseline)
    assert.equal(report.skill_router_top_one.precision, selection.skill_router_top_one.precision)

    writeFileSync(path, '[]')
    const empty = runEvaluation(['--held-out', '--task-results', path])
    assert.deepEqual(empty.verified_task_success.selector, {
      verified: 0, succeeded: 0, failed: 0, unknown: empty.cases, coverage: 0, success_rate: null,
    })
    assert.ok(!('skill_router_top_one' in empty.verified_task_success))
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test('evaluate CLI excludes unavailable classifier selections from verified task outcomes', () => {
  const root = mkdtempSync(join(tmpdir(), 'skill-unavailable-outcomes-'))
  const resultsPath = join(root, 'results.json')
  try {
    const catalog = [{ id: 'alpha', triggers: ['database corruption'] }]
    mkdirSync(join(root, 'alpha'))
    writeFileSync(join(root, 'alpha', 'SKILL.md'), 'Inspect database corruption safely.')
    writeFileSync(join(root, 'catalog.json'), JSON.stringify(catalog))
    const casesPath = join(root, 'cases.json')
    const triggered = 'Inspect database corruption.'
    const untriggered = 'Inspect corruption in database.'
    writeFileSync(casesPath, JSON.stringify([
      { query: triggered, required: ['alpha'] },
      { query: untriggered, required: ['alpha'] },
    ]))
    const unavailable = async () => ({ ok: false })
    writeFileSync(resultsPath, JSON.stringify([
      { query: untriggered, selected: [], success: true, evidence: 'fixture check' },
    ]))

    const report = runEvaluation(
      ['--held-out', '--catalog', root, '--cases', casesPath, '--task-results', resultsPath],
      unavailable,
      false,
    )
    assert.equal(report.mode, 'local Strands')
    assert.equal(report.classifier_failures, 2)
    assert.ok(report.detail.every(row => row.selector_available === false))
    assert.deepEqual(report.detail.map(row => row.previous), [['alpha'], []])
    assert.deepEqual(report.verified_task_success.selector, {
      verified: 0, succeeded: 0, failed: 0, unknown: 2, coverage: 0, success_rate: null,
    })
    assert.deepEqual(report.verified_task_success.trigger_baseline, {
      verified: 1, succeeded: 1, failed: 0, unknown: 1, coverage: 0.5, success_rate: 1,
    })
    const untriggeredRow = report.detail.find(row => row.query === untriggered)
    assert.equal(untriggeredRow.verified_task_success.selector, null)
    assert.deepEqual(untriggeredRow.verified_task_success.trigger_baseline, {
      success: true, evidence: 'fixture check',
    })

    writeFileSync(resultsPath, JSON.stringify([
      { query: triggered, selected: [], success: false, evidence: 'fixture check' },
    ]))
    const rejected = evaluate(
      ['--held-out', '--catalog', root, '--cases', casesPath, '--task-results', resultsPath],
      unavailable,
      false,
    )
    assert.notEqual(rejected.status, 0)
    assert.match(rejected.stderr, /does not match a current selection/)
    assert.equal(rejected.stdout, '')
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test('evaluate CLI verifies pinned task evidence and exports a repeatable bundle', () => {
  const root = mkdtempSync(join(tmpdir(), 'skill-verified-outcomes-'))
  try {
    const query = 'Convert 90 minutes to hours.'
    const protocol = 'pinned acceptance protocol v1\n'
    const protocolPath = join(root, 'protocol.txt')
    writeFileSync(protocolPath, protocol)
    const protocolSha = createHash('sha256').update(protocol).digest('hex')
    const record = {
      version: 1,
      query,
      selected: [],
      protocol_sha256: protocolSha,
      checks: [{ id: 'acceptance-check', status: 'passed', exit_code: 0, timed_out: false, error: null }],
    }
    const evidenceBytes = Buffer.from(JSON.stringify(record, null, 2) + '\n')
    const evidenceSha = createHash('sha256').update(evidenceBytes).digest('hex')
    writeFileSync(join(root, 'evidence.json'), evidenceBytes)
    const resultsPath = join(root, 'results.json')
    writeFileSync(resultsPath, JSON.stringify([
      { query, selected: [], success: true, evidence: { path: 'evidence.json', sha256: evidenceSha } },
    ]))

    const args = ['--held-out', '--task-results', resultsPath, '--task-protocol', protocolPath]
    const report = runEvaluation(args)
    const expectedSuccess = {
      verified: 1, succeeded: 1, failed: 0, unknown: report.cases - 1,
      coverage: 1 / report.cases, success_rate: 1,
    }
    assert.deepEqual(report.verified_task_success.selector, expectedSuccess)
    assert.deepEqual(report.verified_task_success.trigger_baseline, expectedSuccess)
    assert.deepEqual(report.paired_verified_task_success.selector_vs_trigger_baseline, {
      observed: 1,
      unknown: report.cases - 1,
      both_passed: 1,
      both_failed: 0,
      only_selector_passed: 0,
      only_trigger_baseline_passed: 0,
      selector_minus_trigger_baseline_rate: 0,
    })
    const row = report.detail.find(item => item.query === query)
    assert.deepEqual(row.verified_task_success.selector, {
      success: true, evidence: 'evidence.json', evidence_sha256: evidenceSha, verified: true,
    })
    assert.deepEqual(row.verified_task_success.trigger_baseline, row.verified_task_success.selector)

    const bundle = join(root, 'bundle')
    const exported = runEvaluation([...args, '--export', bundle])
    assert.equal(exported.cases, report.cases)
    const reportBytes = readFileSync(join(bundle, 'report.json'))
    assert.deepEqual(JSON.parse(reportBytes.toString('utf8')), exported)
    const index = JSON.parse(readFileSync(join(bundle, 'index.json'), 'utf8'))
    assert.equal(index.version, 1)
    assert.equal(index.evaluator, 'local-skill-router/evaluate.mjs')
    assert.equal(index.report.sha256, createHash('sha256').update(reportBytes).digest('hex'))
    assert.deepEqual(index.inputs.map(item => item.name), ['cases', 'catalog', 'task_protocol', 'task_results'])
    for (const entry of index.inputs) {
      const bytes = readFileSync(join(bundle, entry.path))
      assert.equal(createHash('sha256').update(bytes).digest('hex'), entry.sha256)
    }
    assert.deepEqual(index.evidence, [{
      path: `evidence/${evidenceSha}.json`, sha256: evidenceSha, queries: [query],
    }])
    assert.deepEqual(readFileSync(join(bundle, index.evidence[0].path)), evidenceBytes)

    const refused = evaluate([...args, '--export', bundle])
    assert.notEqual(refused.status, 0)
    assert.match(refused.stderr, /already exists/)
    assert.equal(refused.stdout, '')
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test('evaluate CLI rejects unverified or inconsistent task evidence', () => {
  const root = mkdtempSync(join(tmpdir(), 'skill-bad-evidence-'))
  try {
    const query = 'Convert 90 minutes to hours.'
    const protocol = 'pinned acceptance protocol v1\n'
    const protocolPath = join(root, 'protocol.txt')
    writeFileSync(protocolPath, protocol)
    const protocolSha = createHash('sha256').update(protocol).digest('hex')
    const resultsPath = join(root, 'results.json')
    const evidencePath = join(root, 'evidence.json')
    const passed = { id: 'acceptance-check', status: 'passed', exit_code: 0, timed_out: false, error: null }

    function reject({ checks = [passed], success = true, recordOverrides = {}, raw = null,
      tamper = false, omitProtocol = false, directEvidence = null } = {}, error) {
      let ref
      if (directEvidence) {
        ref = directEvidence
      } else {
        const record = { version: 1, query, selected: [], protocol_sha256: protocolSha,
          checks, ...recordOverrides }
        const bytes = raw === null ? Buffer.from(JSON.stringify(record)) : Buffer.from(raw)
        writeFileSync(evidencePath, bytes)
        ref = { path: 'evidence.json', sha256: createHash('sha256').update(bytes).digest('hex') }
        if (tamper) writeFileSync(evidencePath, Buffer.concat([bytes, Buffer.from('\n')]))
      }
      writeFileSync(resultsPath, JSON.stringify([{ query, selected: [], success, evidence: ref }]))
      const args = ['--held-out', '--task-results', resultsPath]
      if (!omitProtocol) args.push('--task-protocol', protocolPath)
      const result = evaluate(args)
      assert.notEqual(result.status, 0)
      assert.match(result.stderr, error)
      assert.equal(result.stdout, '')
    }

    reject({ checks: [{ ...passed, status: 'failed', exit_code: 1 }] }, /declared success does not match/)
    reject({ success: false }, /declared success does not match/)
    reject({ recordOverrides: { protocol_sha256: '0'.repeat(64) } }, /does not match the pinned task protocol/)
    reject({ recordOverrides: { selected: ['code-review'] } }, /does not match the task selection/)
    reject({ checks: [{ ...passed, exit_code: 1 }] }, /status does not match the check result/)
    reject({ checks: [passed, passed] }, /expected a unique criterion id/)
    reject({ checks: [] }, /expected at least one acceptance check/)
    reject({ recordOverrides: { version: 2 } }, /unsupported verification version/)
    reject({ recordOverrides: { extra: true } }, /invalid verification record/)
    reject({ raw: '{' }, /invalid verification JSON/)
    reject({ tamper: true }, /evidence SHA-256 mismatch/)
    reject({ omitProtocol: true }, /requires --task-protocol/)
    reject({ directEvidence: { path: '../evidence.json', sha256: '0'.repeat(64) } },
      /evidence path must stay inside the results directory/)
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test('evaluate CLI rejects malformed, duplicate and mismatched task evidence', () => {
  const root = mkdtempSync(join(tmpdir(), 'skill-task-results-'))
  const path = join(root, 'results.json')
  try {
    const selection = runEvaluation(['--held-out'])
    const row = selection.detail.find(row => row.class === 'abstention')
    const evidence = { query: row.query, selected: row.chosen, success: true, evidence: 'test fixture' }
    for (const [records, error] of [
      [{}, /Expected a JSON array/],
      [[evidence, { ...evidence, success: false }], /Duplicate task result/],
      [[{ ...evidence, query: row.query + ' ' }], /Unknown held-out query/],
      [[{ ...evidence, selected: ['code-review', 'docker-expert'] }], /does not match a current selection/],
      [[{ ...evidence, selected: ['code-review', 'code-review'] }], /Invalid task result/],
      [[{ ...evidence, success: 'true' }], /Invalid task result/],
      [[{ ...evidence, evidence: ' ' }], /Invalid task result/],
    ]) {
      writeFileSync(path, JSON.stringify(records))
      const result = evaluate(['--held-out', '--task-results', path])
      assert.notEqual(result.status, 0)
      assert.match(result.stderr, error)
      assert.equal(result.stdout, '')
    }
    for (const args of [['--task-results', path], ['--held-out', '--task-results'],
      ['--held-out', '--task-results', path, '--task-results', path]]) {
      const result = evaluate(args)
      assert.notEqual(result.status, 0)
      assert.match(result.stderr, /Use --task-results <file> once with --held-out/)
    }
  } finally { rmSync(root, { recursive: true, force: true }) }
})
