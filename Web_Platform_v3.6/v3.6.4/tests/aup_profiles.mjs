import assert from 'node:assert/strict'
import test from 'node:test'
import { generationChanges, temperatureIssue } from '../frontend/src/utils/generation.js'
import { configContext,knownAupLimit,readAupConfig } from '../frontend/src/utils/aupTokenLimits.js'
import { aupProfileIssue, cleanAupProfile, sameAupVersion, matchingAupProfiles, aupGeneration,
  aupProfileOptions,profileForSession,baselineAupProfiles,aupParameterDiff,
  replaceAupProfile, readAupProfiles, aupProfileKey } from '../frontend/src/utils/aupProfiles.js'

const commit='a'.repeat(40)
const profile={id:'@aup:one', label:'温度对照', repo:'example/Model', ref:commit, dtype:'bfloat16',
  temperature:0.25, max_tokens:2048, max_prompt_chars:60000, context_window:8192}

test('practice 1 lists each saved profile once, independent of loading and unloading',()=>{
  const session={ready:true,repo:profile.repo,dtype:profile.dtype,commit,ref:'main'}
  assert.deepEqual(aupProfileOptions([],session),[])
  const expected={id:profile.id,ready:true,label:profile.label}
  assert.deepEqual(aupProfileOptions([profile],session),[expected])
  for(const changed of [null,{...session,ready:false},{...session,dtype:'float16'},{...session,commit:'b'.repeat(40)}])
    assert.deepEqual(aupProfileOptions([profile],changed),[{...expected,ready:false}])
  const second={...profile,id:'@aup:two',temperature:0.7}
  const choices=aupProfileOptions([profile,second],session)
  assert.deepEqual(choices.map(p=>p.id),[profile.id,second.id])
  assert.notEqual(choices[0].label,choices[1].label)
  assert.equal(profileForSession([profile,second],session,second.id),second)
  assert.equal(profileForSession([profile,second],session,'@active'),null)
  assert.equal(profileForSession([profile],session,'@active'),profile)
  assert.equal(profileForSession([],{...session,ready:false}),null)
})

test('practice 3 explains differences without changing the historical experiment or its submitted overrides',()=>{
  const original=Object.freeze({model_mode:'aup',aup_transport:'attended_session',model:profile.repo,
    aup_model_revision:commit,aup_dtype:'bfloat16',max_tokens:2048,temperature:0,max_prompt_chars:60000,context_window:32768})
  const settings=Object.freeze({...profile,max_tokens:16384,temperature:0.2,max_prompt_chars:100000000,context_window:32768})
  assert.deepEqual(baselineAupProfiles([settings],original,null),[settings])
  assert.deepEqual(aupParameterDiff(settings,original),{temperature:0.2,max_tokens:16384,max_prompt_chars:100000000})
  assert.deepEqual(aupParameterDiff({...settings,context_window:null},original),aupParameterDiff(settings,original))
  assert.deepEqual(aupParameterDiff(original,original),{})
  assert.deepEqual(aupParameterDiff(null,original),{})
  for(const changed of [{aup_dtype:'float16'},{model_mode:'local'},{aup_transport:'other'},
    {model:'other/model'},{aup_model_revision:'main'},{aup_model_revision:'b'.repeat(40)}])
    assert.deepEqual(baselineAupProfiles([settings],{...original,...changed},null),[])
  const branch={...settings,ref:'main'}
  const session={ready:true,repo:profile.repo,commit,ref:'main',dtype:profile.dtype}
  assert.deepEqual(baselineAupProfiles([branch],original,null),[])
  assert.deepEqual(baselineAupProfiles([branch],original,session),[branch])
  assert.deepEqual(baselineAupProfiles([branch],original,{...session,commit:'b'.repeat(40)}),[])
})

test('temperature boundaries allow decimal inputs without coercing blanks or invalid values',()=>{
  for (const value of [0,0.1,'0.25',0.73,1,2]) assert.equal(temperatureIssue(value),'')
  for (const value of ['',null,undefined,false,' ',NaN,Infinity,'oops',-0.1,2.01]) assert.ok(temperatureIssue(value))
  assert.ok(temperatureIssue(0,true))
  assert.equal(temperatureIssue(0.1,true),'')
})

test('AUP generation settings have a fixed allowlist, no account, server or payment data',()=>{
  const stored=cleanAupProfile({...profile,api_key:'discard',site:'discard',session_id:11,budget:42,
    endpoint:'discard',gpu:'discard',minutes:30,keep_cache:true})
  assert.deepEqual(stored,{...profile,retain:true})
  assert.equal(cleanAupProfile({...profile,retain:false}).retain,false)
  assert.ok(!Object.hasOwn(aupGeneration(stored),'retain'))
  assert.deepEqual(aupGeneration(stored),{temperature:0.25,max_tokens:2048,max_prompt_chars:60000,context_window:8192})
  assert.equal(cleanAupProfile({...profile,context_window:''}).context_window,null)
  assert.equal(cleanAupProfile({...profile,context_window:null,ref:''}).ref,'main')
  assert.equal(aupProfileIssue(profile),'')
  assert.equal(aupProfileIssue({...profile,context_window:null,max_tokens:16384}),'')
  for(const bad of [{label:''},{repo:'unqualified'},{ref:'../other'},{dtype:'int8'},
    {temperature:3},{max_tokens:0},{max_tokens:16385},{max_tokens:1.5},{max_prompt_chars:-1},
    {context_window:0},{context_window:2048},{context_window:3.1}]) assert.ok(aupProfileIssue({...profile,...bad}))
  assert.ok(aupProfileIssue(profile,4096))
  assert.ok(aupProfileIssue({...profile,context_window:null},1024))
})

test('AUP reports context from the selected release only, never a user window or another session',()=>{
  const selected={...profile,repo:'Qwen/Qwen2.5-Coder-7B-Instruct',ref:'c03e6d358207e414f1eca0bb1891e29f1db0e242'}
  assert.equal(knownAupLimit(selected).context,32768)
  assert.equal(knownAupLimit({...selected,ref:'main'}),null)
  assert.equal(knownAupLimit({...selected,ref:'c03e6d358207'}),null)
  assert.equal(knownAupLimit({...selected,repo:'other/model'}),null)
  const active={repo:profile.repo,ref:'main',commit,dtype:'bfloat16',context_limit:16384,state:'prepared'}
  assert.equal(knownAupLimit(profile,active).context,16384)
  assert.equal(knownAupLimit({...profile,ref:'main'},{...active,ready:true}).live,true)
  for(const diff of [{simulated:true},{context_limit:0},{context_limit:1.2},{context_limit:true},
    {state:'stopped'},{commit:'b'.repeat(40)},{dtype:'float16'},{repo:'some/other'}])
    assert.equal(knownAupLimit(profile,{...active,...diff}),null)
  assert.equal(knownAupLimit(selected,{...active,repo:selected.repo,commit:selected.ref}).context,16384)
})

test('read only text context limits and reject unsafe lookups before network access',async()=>{
  assert.equal(configContext({max_position_embeddings:4096,max_length:20,sliding_window:4}),4096)
  assert.equal(configContext({text_config:{max_position_embeddings:32768},max_position_embeddings:128}),32768)
  assert.equal(configContext({n_positions:8192}),8192)
  for(const x of [null,{}, {max_length:512}, {max_position_embeddings:-1}, {max_position_embeddings:true},
    {max_position_embeddings:1e30},{max_position_embeddings:2048.5},{model_max_length:2e40}])
    assert.equal(configContext(x),null)
  for(const x of [{repo:'hf_secret/repo'},{ref:'../main'},{repo:'https://example.invalid/model'}])
    await assert.rejects(readAupConfig({...profile,...x}),/模型 ID/)
})

test('only the same model, version and precision can receive a profile',()=>{
  const model={repo:profile.repo,ref:'main',commit,dtype:profile.dtype}
  assert.equal(sameAupVersion(profile,model),true)
  assert.equal(sameAupVersion({...profile,ref:'main'},model),true)
  for(const change of [{repo:'example/Other'},{commit:'b'.repeat(40)},{dtype:'float16'},{commit:null}])
    assert.equal(sameAupVersion(profile,{...model,...change}),false)
  assert.equal(sameAupVersion({...profile,ref:'main'},{...model,ref:'dev'}),false)
  assert.deepEqual(matchingAupProfiles([profile],model),[])
  assert.deepEqual(matchingAupProfiles([profile],{...model,ready:true}),[profile])
})

test('editing generation defaults retains manual overrides until explicit restore',()=>{
  const old=aupGeneration(profile)
  const current={...old,temperature:0,max_tokens:1536}
  const next={...old,temperature:0.7,max_prompt_chars:45000,context_window:32768,max_tokens:3072}
  const patch=generationChanges(current,old,next)
  assert.deepEqual(patch,{max_prompt_chars:45000,context_window:32768})
  assert.equal({...current,...patch}.temperature,0)
  assert.deepEqual(generationChanges(current,null,next),next)
})

test('saving, editing, copying and removing browser profiles never alters model bookmarks',()=>{
  const map=new Map([['utt4.cloud','preserve']])
  const store={getItem:key=>map.get(key), setItem:(key,value)=>map.set(key,value)}
  replaceAupProfile(profile.id,profile,store)
  replaceAupProfile('@aup:two',{...profile,id:'@aup:two',label:'第二组'},store)
  assert.equal(readAupProfiles(store).length,2)
  replaceAupProfile(profile.id,{...profile,temperature:0,retain:false},store)
  assert.equal(readAupProfiles(store).find(p=>p.id===profile.id).temperature,0)
  assert.equal(readAupProfiles(store).find(p=>p.id===profile.id).retain,false)
  replaceAupProfile(profile.id,null,store)
  assert.deepEqual(readAupProfiles(store).map(p=>p.id),['@aup:two'])
  assert.equal(map.get('utt4.cloud'),'preserve')
  map.set(aupProfileKey,'invalid')
  assert.deepEqual(readAupProfiles(store),[])
  assert.throws(()=>replaceAupProfile(profile.id,profile,store))
  assert.equal(map.get(aupProfileKey),'invalid')
})
