import { test } from 'node:test'
import assert from 'node:assert/strict'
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
