export function formatBytes(n){
 if(!Number.isSafeInteger(n)||n<0)return '—'
 const i=Math.min(4,Math.floor(Math.log(Math.max(1,n))/Math.log(1024)))
 return (n/1024**i).toFixed(i?2:0)+' '+['B','KiB','MiB','GiB','TiB'][i]
}

export function formatElapsed(value){
 const sec=Math.max(0,Math.floor(Number(value)||0))
 return Math.floor(sec/60)+' 分 '+(sec%60)+' 秒'
}

// Only an actual portal quotation can supply a cost. Never subtract a budget,
// a stale launch estimate or a previous invoice from the current balance.
export function quotePoints(balance,quote){
 const points=n=>Number.isSafeInteger(n)&&n>=0?n:null
 const available=points(balance),cost=points(quote?.cost)
 const remaining=available!==null && cost!==null && !quote.blocked ? available-cost : null
 return {available,cost,remaining}
}

export function choiceIssue(choice){
 const repo=choice.repo||'',version=choice.ref||'main'
 if(!repo)return '请填写组织名/模型名，或选择上方的云端已有模型。'
 if(!repo.includes('/'))return '模型 ID 缺少组织名。请从模型主页复制完整的“组织名/模型名”。'
 if(!/^[a-zA-Z0-9_][\w.-]{0,95}\/[a-zA-Z0-9_][\w.-]{0,95}$/.test(repo)||repo.includes('..'))
  return '请填写完整的“组织名/模型名”，不要填写文件路径。'
 if(!/^[a-zA-Z0-9_][\w.-]{0,95}$/.test(version)||version.includes('..'))return '请核对版本或提交号，可留空使用 main。'
 if(/(?:hf_|sk-|AKIA|secret|password|token=)/i.test(repo+' '+version))return '请勿在模型 ID 或版本中填写凭据。'
 return ''
}

export function repositoryFromLink(text){
 const m=/^https:\/\/huggingface\.co\/([\w.-]+\/[\w.-]+)(?:\/tree\/([\w.-]+))?\/?$/i.exec(text.trim())
 if(!m||choiceIssue({repo:m[1],ref:m[2]}))return null
 return {repo:m[1],ref:m[2]||'main'}
}
