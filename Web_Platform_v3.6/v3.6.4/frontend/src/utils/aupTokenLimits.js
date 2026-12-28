import {choiceIssue} from '../cloudDisplay.js'
import {examples} from '../legacyModels.js'
import {sameAupVersion} from './aupProfiles.js'

const commitPattern=/^[a-f0-9]{40}$/i
const configBytes=512*1024
const valid=n=>Number.isSafeInteger(n) && n>=2 && n<=10000000

// Never interpret generation defaults (max_length), token budgets, sliding
// windows or a rope multiplier as the model's total context.
export function configContext(config) {
  const text=config?.text_config ?? config
  for(const key of ['max_position_embeddings','n_positions','max_sequence_length','seq_length','n_ctx']){
    if(text?.[key]!=null)return valid(text[key]) ? text[key] : null
  }
  return null
}

export function knownAupLimit(draft,session) {
  if(!draft || choiceIssue(draft))return null
  if((session?.ready || session?.state==='prepared') && session.simulated!==true &&
     sameAupVersion(draft,session) && valid(session.context_limit)){
    return {context:session.context_limit,source:session.ready?'当前 AUP 已加载模型':'当前 AUP 预检',live:true}
  }
  if(!commitPattern.test(draft.ref))return null
  const match=examples.find(([repo,commit])=>repo===draft.repo && commit===draft.ref.toLowerCase())
  return match ? {context:match[2],source:'本地资料库 · 此版本的公开配置'} : null
}

// Only run on explicit request. Use the fixed public origin and omit all
// credentials, referrers, workspace identifiers and prompt data.
export async function readAupConfig(draft,signal) {
  if(choiceIssue(draft))throw Error('请先核对模型 ID 和版本。')
  const ref=draft.ref || 'main'
  const url='https://huggingface.co/'+draft.repo+'/raw/'+encodeURIComponent(ref)+'/config.json'
  const response=await fetch(url,{signal,credentials:'omit',referrerPolicy:'no-referrer',
    redirect:'error',cache:'no-store',mode:'cors'})
  if(!response.ok)throw Error('无法读取该版本的公开配置。')
  const commit=response.headers.get('x-repo-commit')
  if(commit && commitPattern.test(ref) && commit.toLowerCase()!==ref.toLowerCase())throw Error('模型版本不匹配。')
  const reader=response.body.getReader()
  const decoder=new TextDecoder()
  let size=0,body=''
  try {
    for(;;){
      const {done,value}=await reader.read()
      if(done)break
      size+=value.byteLength
      if(size>configBytes)throw Error('公开配置过大。')
      body+=decoder.decode(value,{stream:true})
    }
  } finally { await reader.cancel().catch(()=>{}) }
  const context=configContext(JSON.parse(body+decoder.decode()))
  if(!context)return null
  return {context,source:'Hugging Face · '+(commitPattern.test(commit)?commit.slice(0,12):ref)}
}
