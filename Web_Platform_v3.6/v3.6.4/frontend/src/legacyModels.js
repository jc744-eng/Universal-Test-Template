import {choiceIssue} from './cloudDisplay.js'

// Public revisions of models used by earlier template examples. These are
// offline lookup candidates, never defaults, remote requests or download rules.
// The last field is max_position_embeddings from that commit's public
// config.json. Never extrapolate it to a different revision or a moving branch.
export const examples = [
  ['Qwen/Qwen2.5-0.5B-Instruct', '7ae557604adf67be50417f59c2c2f167def9a775', 32768],
  ['Qwen/Qwen2.5-Coder-1.5B-Instruct', '2e1fd397ee46e1388853d2af2c993145b0f1098a', 32768],
  ['Qwen/Qwen2.5-Coder-7B-Instruct', 'c03e6d358207e414f1eca0bb1891e29f1db0e242', 32768],
]

// Same ASCII JSON encoding (including the space) as _identity in attended_cache.
function validPair(repo, commit) {
  return typeof repo === 'string' && typeof commit === 'string' &&
    /^[0-9a-f]{40}$/.test(commit) && !choiceIssue({repo, ref:commit})
}

export async function legacyIdentity(repo, commit) {
  if (!validPair(repo, commit)) return ''
  const bytes = new TextEncoder().encode(`["${repo}", "${commit}"]`)
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes)
  return Array.from(new Uint8Array(digest), v => v.toString(16).padStart(2,'0')).join('')
}

// Keep the worker's key, location and verified repo/commit intact. A pre-upgrade
// server only returns the short location, so any such match remains provisional.
export async function identifyLegacy(models, {profiles=[], experiments=[], session={}}={}) {
  if (!models.some(m => m.source==='legacy' && !m.repo) || !globalThis.crypto?.subtle) return models
  const pairs = new Map()
  function add(repo, commit) {
    if (!validPair(repo, commit)) return
    pairs.set(repo+'@'+commit, {repo, commit})
  }
  for (const [repo,commit] of examples) add(repo,commit)
  add(session?.repo, session?.commit)
  for (const entry of models) add(entry.repo, entry.commit)
  for (const profile of profiles) {
    add(profile?.repo, profile?.ref)
    add(profile?.repo, profile?.resolvedCommit)
  }
  for (const run of experiments) {
    if (run?.model_mode==='aup' && run.aup_transport==='attended_session' && !run.cloud_simulated)
      add(run.model, run.aup_model_revision)
  }
  const index = new Map()
  const results = await Promise.all([...pairs.values()].map(async pair =>
    [await legacyIdentity(pair.repo, pair.commit), pair]))
  for (const [id, pair] of results) {
    if (!id) continue
    for (const k of [id, id.slice(0,12)]) index.set(k, index.has(k) ? null : pair)
  }
  return models.map(row => {
    if (row.source!=='legacy' || row.repo || typeof row.location!=='string' || !/^[0-9a-f]{12}$/.test(row.location)) return row
    const id = row.legacy_id ?? row.location
    if (row.legacy_id != null && (typeof id!=='string' || !/^[0-9a-f]{64}$/.test(id) || !id.startsWith(row.location))) return row
    const match = index.get(id)
    return match ? {...row, match:{...match, provisional:id.length!==64}} : row
  })
}

export function confirmedLegacy(rows, key, prepared) {
  // Only the unmodified identity returned by the Jupyter worker can confirm a match.
  return validPair(prepared?.repo, prepared?.commit) && rows.some(row =>
    row.source==='legacy' && row.key===key && row.repo===prepared.repo && row.commit===prepared.commit)
}
