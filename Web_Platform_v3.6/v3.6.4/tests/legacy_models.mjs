// node --test tests/legacy_models.mjs     (Node 22+, no connections or model files)
import {test} from 'node:test'
import assert from 'node:assert/strict'
import {confirmedLegacy, identifyLegacy, legacyIdentity} from '../frontend/src/legacyModels.js'

const repo = 'Qwen/Qwen2.5-Coder-7B-Instruct'
const commit = 'c03e6d358207e414f1eca0bb1891e29f1db0e242'
const base = Object.freeze({source:'legacy', location:'27ed5f52660c', key:'opaque', repo:'', commit:'',
                            count:6, layout_complete:false, owned:false})
const id = await legacyIdentity(repo,commit)
const example = {repo:'Example/Other-Version', commit:'a'.repeat(40)}
const otherId = await legacyIdentity(example.repo, example.commit)
const unknown = {...base,legacy_id:otherId,location:otherId.slice(0,12)}
const run = {model_mode:'aup',aup_transport:'attended_session',model:example.repo,aup_model_revision:example.commit}

test('old service short ID, incomplete files and unchanged permissions',async()=>{
  assert.equal(id.slice(0,12),base.location)
  const [row] = await identifyLegacy([base])
  assert.deepEqual(row,{...base,match:{repo,commit,provisional:true}})
  assert.equal(confirmedLegacy([row],base.key,{repo,commit}),false)
})
test('full ID takes priority over the short ID',async()=>{
  const [row] = await identifyLegacy([{...base,legacy_id:id}])
  assert.deepEqual(row.match,{repo,commit,provisional:false})
  for (const legacy_id of [id.slice(0,12)+'b'.repeat(52),id.slice(0,12),otherId,0,'']) {
    const [bad] = await identifyLegacy([{...base,legacy_id}])
    assert.equal(bad.match,undefined)
  }
})
test('custom versions can come from a pinned profile, resolved branch, run or preflight',async()=>{
  for (const source of [
    {profiles:[{repo:example.repo,ref:example.commit}]},
    {profiles:[{repo:example.repo,ref:'main',resolvedCommit:example.commit}]},
    {experiments:[run]}, {session:example}
  ]) {
    const [row] = await identifyLegacy([unknown],source)
    assert.deepEqual(row.match,{...example,provisional:false})
  }
})
test('ignore unrelated runs, moving refs, unsafe names, and unknown versions',async()=>{
  const profiles=[{repo:example.repo,ref:'main'}]
  const experiments=[{...run,cloud_simulated:true},{...run,model_mode:'local'},{...run,aup_transport:'other'}]
  assert.deepEqual(await identifyLegacy([unknown],{profiles,experiments}),[unknown])
  assert.equal(await legacyIdentity('private/../folder',commit),'')
  assert.equal(await legacyIdentity('a/password',commit),'')
  assert.equal(await legacyIdentity(repo,'main'),'')
})
test('worker names stay authoritative, duplicate sources are unambiguous',async()=>{
  const hub={...example,source:'hub'}
  const [named,matched]=await identifyLegacy([hub,unknown],{experiments:[run,run]})
  assert.equal(named,hub)
  assert.deepEqual(matched.match,{...example,provisional:false})
})
test('confirmation requires the same selected row, repository and immutable version',()=>{
  const row={...base,repo,commit}
  assert.equal(confirmedLegacy([row],base.key,{repo,commit}),true)
  for (const change of [{source:'hub'},{key:'other'},{repo:'Else/Other'},{commit:example.commit}]){
    assert.equal(confirmedLegacy([{...row,...change}],base.key,{repo,commit}),false)
  }
  assert.equal(confirmedLegacy([],base.key,{repo,commit}),false)
})
