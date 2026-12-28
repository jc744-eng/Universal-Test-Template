import {choiceIssue} from '../cloudDisplay.js'
import {temperatureIssue} from './generation.js'

// Keep inference defaults separate from bookmarks, browser authentication and the GPU session.
export const aupProfileKey='utt4.aupProfiles'
export const aupMaxOutput=16384
export const isAupProfileId=id=>typeof id==='string' && /^@aup:[a-zA-Z0-9_-]+$/.test(id)

export function aupGeneration(p) {
  return {temperature:p.temperature, max_tokens:p.max_tokens, max_prompt_chars:p.max_prompt_chars,
    context_window:p.context_window === '' ? null : p.context_window ?? null}
}

export function sameAupVersion(profile, model) {
  if (!profile?.repo || !model?.repo || profile.repo!==model.repo || profile.dtype!==model.dtype) return false
  const ref=profile.ref || 'main'
  if (/^[a-f\d]{40}$/i.test(ref) && model.commit) return ref.toLowerCase()===model.commit.toLowerCase()
  return ref===model.ref || ref===model.commit
}

// Derived experiments inherit the version from the execution, even when
// their browser profile has changed or no longer exists.
export function inheritedSessionIssue(source, session) {
  if (!session?.ready) return '当前云端推理会话未就绪。'
  if (!source?.model || session.repo !== source.model) return '当前云端模型与来源实验不一致。'
  const commit = String(source.aup_model_revision || '').trim()
  if (/^[a-f\d]{40,64}$/i.test(commit) && commit.toLowerCase() !== String(session.commit || '').toLowerCase()) {
    return '模型提交版本不匹配，来源版本为 ' + commit.slice(0, 12) + '。'
  }
  if (source.aup_dtype && source.aup_dtype !== session.dtype) {
    return '模型精度不匹配，来源精度为 ' + source.aup_dtype + '。'
  }
  return ''
}

export function matchingAupProfiles(profiles,session) {
  return session?.ready ? profiles.filter(profile=>sameAupVersion(profile,session)) : []
}

// A live session supplies readiness, never a second choice next to a profile.
export function aupProfileOptions(profiles,session) {
  const names=new Set(), repeated=new Set()
  for(const {label} of profiles){
    if(names.has(label))repeated.add(label)
    names.add(label)
  }
  return profiles.map(p=>({
    id:p.id, ready:!!session?.ready && sameAupVersion(p,session),
    label:repeated.has(p.label) ? p.label+' · 温度 '+p.temperature+' · 输出 '+p.max_tokens : p.label
  }))
}

// Resolve the old session-only selection or an explicit "use this loaded model".
// When multiple parameter sets match, let the user decide.
export function profileForSession(profiles,session,id) {
  const matches=matchingAupProfiles(profiles,session)
  return matches.find(p=>p.id===id) || (matches.length===1 ? matches[0] : null)
}

// The baseline identifies the model even after shut-down. A branch is only
// trustworthy if the live session resolves it to that exact baseline commit.
export function baselineAupProfiles(profiles,base,session) {
  if(base?.model_mode!=='aup' || base.aup_transport!=='attended_session' ||
     !/^[a-f\d]{40}$/i.test(base.aup_model_revision || ''))return []
  const model={repo:base.model,commit:base.aup_model_revision,dtype:base.aup_dtype}
  if(session?.ready && sameAupVersion({...model,ref:model.commit},session))model.ref=session.ref
  return profiles.filter(p=>sameAupVersion(p,model))
}

// Never replace model identity or experiment fields with a browser profile.
// A blank window inherits the baseline's measured limit. Equal values are
// left inherited so they never count as changed variables in the audit.
export function aupParameterDiff(profile,base) {
  if(!profile)return {}
  return Object.fromEntries(Object.entries(aupGeneration(profile))
    .filter(([key,value])=>value!=null && value!==base[key]))
}

export function aupProfileIssue(p, limit) {
  const identity=choiceIssue(p)
  if (identity) return identity
  if (!['bfloat16','float16'].includes(p.dtype)) return '请选择 BF16 或 FP16。'
  if (!p.label?.trim() || p.label.length>120) return '档案名称须填写 1 到 120 个字符。'
  const temp=temperatureIssue(p.temperature)
  if (temp) return temp
  if (!Number.isSafeInteger(p.max_tokens) || p.max_tokens<1 || p.max_tokens>aupMaxOutput)
    return '最大输出须为 1 到 16,384 之间的整数。'
  if (!Number.isSafeInteger(p.max_prompt_chars) || p.max_prompt_chars<1) return '提示词字符上限须为正整数。'
  const window=aupGeneration(p).context_window
  if (window!=null && (!Number.isSafeInteger(window) || window<2)) return '总上下文须留空或填写至少 2 Token 的整数。'
  if (limit && window>limit) return '总上下文超过当前模型上限 '+limit+' Token。'
  if ((window || limit) && p.max_tokens>=(window || limit)) return '最大输出必须小于总上下文，请为输入留出空间。'
  return ''
}

export function cleanAupProfile(p) {
  if (!isAupProfileId(p?.id) || typeof p.repo!=='string' || typeof p.label!=='string' ||
      typeof p.ref!=='string' || typeof p.temperature!=='number' || aupProfileIssue(p)) return null
  // Older profiles used the workspace's default (retain). Store only this
  // preference, never a live session's keep_cache command or its credentials.
  return {id:p.id,label:p.label.trim(),repo:p.repo,ref:p.ref || 'main',dtype:p.dtype,
    retain:p.retain!==false,...aupGeneration(p)}
}

function readList(storage) {
  const raw=storage.getItem(aupProfileKey)
  const entries=raw==null ? [] : JSON.parse(raw)
  if (!Array.isArray(entries)) throw new Error()
  return entries
}

export function readAupProfiles(storage) {
  try { return readList(storage || localStorage).map(cleanAupProfile).filter(Boolean) }
  catch { return [] }
}

export function replaceAupProfile(id, value, storage) {
  const entry=value===null ? null : cleanAupProfile(value)
  if (!isAupProfileId(id) || (value!==null && entry?.id!==id)) throw new Error('请检查 AUP 档案参数。')
  try {
    const target=storage || localStorage
    const next=readList(target).filter(row=>row?.id!==id)
    if (entry) next.unshift(entry)
    target.setItem(aupProfileKey,JSON.stringify(next))
    return next.map(cleanAupProfile).filter(Boolean)
  } catch { throw new Error('无法更新本浏览器的 AUP 档案。请检查站点存储和已有档案。') }
}
