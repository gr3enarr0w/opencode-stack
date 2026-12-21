import { test } from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { buildIndex, candidates, compatible, select } from './selector.mjs'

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

test('evaluate CLI runs the synthetic held-out cases only when requested', () => {
  const script = fileURLToPath(new URL('./evaluate.mjs', import.meta.url))
  const run = (...args) => JSON.parse(execFileSync(process.execPath, [script, '--fixture', ...args], {
    encoding: 'utf8',
    env: { ...process.env, OPENCODE_SKILL_CLASSIFIER_URL: 'http://127.0.0.1:9/v1/systemone' },
    timeout: 10000,
  }))

  const defaults = run()
  assert.equal(defaults.cases, 4)
  assert.deepEqual(defaults.detail.map(row => row.required), [
    ['bug-reproduction-brief', 'test-gap-audit'],
    ['create-specification', 'create-implementation-plan'],
    ['docker-expert', 'code-review'],
    [],
  ])
  assert.ok(defaults.detail.every(row => !('shortlist_recall' in row)))

  const heldOut = run('--held-out')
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
