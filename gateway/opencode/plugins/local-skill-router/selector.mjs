import { readFileSync, realpathSync } from 'node:fs'
import { join, sep } from 'node:path'

const words = text => new Set(text.toLowerCase().match(/[a-z0-9]{3,}/g) || [])
const stop = new Set('the and for with from that this when your into using use skill workflow task can should will have are not you'.split(' '))
const terms = text => new Set([...words(text)].filter(word => !stop.has(word)))

// Only catalog entries with a local, contained workflow are eligible.
export function buildIndex(root, entries) {
  const base = realpathSync(root)
  const seen = new Set()
  return entries.flatMap(entry => {
    if (entry.approved === false || entry.hidden === true || !/^[a-z0-9][a-z0-9-]{0,63}$/.test(entry.id) || seen.has(entry.id)) return []
    try {
      const path = realpathSync(join(base, entry.id, 'SKILL.md'))
      if (!path.startsWith(base + sep)) return []
      const content = readFileSync(path, 'utf8')
      const triggers = Array.isArray(entry.triggers) ? entry.triggers.filter(t => typeof t === 'string') : []
      const body = content.replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n/, '')
      seen.add(entry.id)
      return [{ ...entry, path, body, triggers, terms: terms(`${entry.id.replaceAll('-', ' ')} ${triggers.join(' ')} ${content.slice(0, 12000)}`), criteria: entry.criteria || (triggers.length ? triggers.join('; ') : body.slice(0, 300)) }]
    } catch { return [] }
  })
}

export function candidates(index, query, limit = 8) {
  const queryTerms = terms(query)
  if (!queryTerms.size) return []
  return index.map(entry => {
    let score = 0
    for (const term of queryTerms) if (entry.terms.has(term)) score++
    for (const trigger of entry.triggers) if (trigger.length > 2 && query.toLowerCase().includes(trigger.toLowerCase())) score += 4
    return { entry, score }
  }).filter(item => item.score >= 2).sort ( (a,b) => b.score - a.score || a.entry.id.localeCompare(b.entry.id)).slice(0, limit).map(item => item.entry)
}

export function compatible(selected, index) {
  const byId = new Map(index.map(entry => [entry.id, entry]))
  const result = []
  for (const id of selected) {
    const item = byId.get(id)
    if (!item || result.includes(id)) continue
    const conflicts = Array.isArray(item.conflicts) ? item.conflicts : []
    const duplicates = Array.isArray(item.duplicates) ? item.duplicates : []
    if (result.some(other => conflicts.includes(other) || duplicates.includes(other) ||
      (byId.get(other).conflicts || []).includes(id) || (byId.get(other).duplicates || []).includes(id))) continue
    result.push(id)
  }
  return result
}

export async function selectWithStatus(query, entries, endpoint, fetcher = fetch) {
  if (!entries.length) return { skills: [], available: true }
  const questions = Object.fromEntries(entries.map((entry, i) => [`skill${i}`, {
    type: 'choice', instructions: `Does workflow ${entry.id} directly help execute this request? Select independently; complementary workflows may both apply.`,
    criteria: { yes: entry.criteria, no: 'Unnecessary, tangential, or inappropriate for this request.' },
  }]))
  try {
    const url = new URL(endpoint)
    if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || url.username || url.password) return { skills: [], available: false }
    const response = await fetcher(url, { method: 'POST', redirect: 'error', headers: { 'Content-Type': 'application/json' }, signal: AbortSignal.timeout(3000), body: JSON.stringify({ model: 'strands-decider:2b-nvfp4', state: query, keep_alive: '5m', questions }) })
    if (!response.ok) return { skills: [], available: false }
    const data = await response.json()
    const chosen = entries.filter((_, i) => { const answer = data?.answers?.[`skill${i}`]; return answer?.choice === 'yes' && !answer.abstain && !answer.low_confidence }).map(entry => entry.id)
    return { skills: compatible(chosen, entries), available: true }
  } catch { return { skills: [], available: false } }
}

export async function select(query, entries, endpoint, fetcher = fetch) {
  return (await selectWithStatus(query, entries, endpoint, fetcher)).skills
}
