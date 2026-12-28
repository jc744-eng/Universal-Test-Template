import { scaled } from './rateMath'

function requireMatch(ok) {
  if (!ok) throw new Error('Inconsistent planning evidence')
}

// Match the server's sorted, ASCII-only representation. These records use
// decimal strings for prices and safe integers for counts and durations.
function canonical(value) {
  if (Array.isArray(value)) return '['+value.map(canonical).join(',')+']'
  if (value && typeof value==='object') {
    return '{'+Object.keys(value).sort().map(k=>canonical(k)+':'+canonical(value[k])).join(',')+'}'
  }
  if (typeof value==='number') requireMatch(Number.isSafeInteger(value))
  return JSON.stringify(value).replace(/[^\x20-\x7e]/g, c=>'\\u'+c.charCodeAt(0).toString(16).padStart(4,'0'))
}
const same = (a,b) => canonical(a) === canonical(b)

async function checkDigest(record) {
  const {sha256,...fields} = record
  const bytes = new TextEncoder().encode(canonical(fields))
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  requireMatch(sha256===Array.from(new Uint8Array(digest), x=>x.toString(16).padStart(2,'0')).join(''))
}

// Only amounts already covered by both digests reach this conversion.
// Multiplication can retain insignificant zeros beyond the meter's scale.
function amount(value) {
  requireMatch(typeof value==='string' && /^\d{1,30}(\.\d+)?$/.test(value))
  const [whole,tail='']=value.split('.')
  requireMatch(!/[1-9]/.test(tail.slice(12)))
  return BigInt(whole+tail.slice(0,12).padEnd(12,'0'))
}

function checkBudgetReasons(report, status) {
  const {checks,blockers} = report
  const expected = status==='within_estimate' ? [] : ['budget_'+status]
  requireMatch(same(Object.keys(checks).sort(), ['current','directory_only','platform_only']))
  const reasons = list => {
    requireMatch(Array.isArray(list) && list.every(key=>typeof key==='string'))
    return list.filter(key=>key.startsWith('budget_'))
  }
  requireMatch(same(reasons(blockers),expected) && same(reasons(checks.current),expected))
  requireMatch(!reasons(checks.platform_only).length && !reasons(checks.directory_only).length)
}

function checkCost(env, report, route) {
  const {budget} = report, {plan,billing} = env
  requireMatch(budget.enforceable===false && budget.reserved===false && budget.actual===null &&
    budget.upper_bound===null && budget.unit===billing.unit && billing.amount===null &&
    billing.status==='planned' && billing.upper_bound===null)
  const limit = budget.limit
  requireMatch(limit===null || (typeof limit==='string' && /^(0|[1-9]\d{0,29})(\.\d{1,12})?$/.test(limit)))
  if (route!=='new_resource') {
    const status = route==='reuse'?'service_unknown':'source_unknown'
    requireMatch(!Object.hasOwn(budget,'basis') && budget.estimate===null && budget.comparison===status)
    return status
  }
  const {basis,estimate} = billing
  requireMatch(same(basis,budget.basis) && same(estimate,budget.estimate) && basis.meter==='minute')
  const keys = plan.candidates
  requireMatch(Array.isArray(keys) && same(keys,report.proposal.candidates) &&
    keys.every(k=>Object.hasOwn(basis.rates,k)) && Object.keys(basis.rates).length===keys.length)
  const rates = keys.map(k=>scaled(basis.rates[k]))
  let status = limit===null?'not_set':'unknown'
  if (basis.enabled===true && env.hardware.requirements.gpu_count===1 && rates.length &&
      rates.every(v=>v!==null)) {
    const amounts = rates.map(n=>n*BigInt(plan.minutes))
    const low=amounts.reduce((a,b)=>a<b?a:b), high=amounts.reduce((a,b)=>a>b?a:b)
    requireMatch(estimate.length===2 && low===amount(estimate[0]) && high===amount(estimate[1]))
    if (limit!==null) {
      const cap=amount(limit)
      status=low>cap?'over':high>cap?'partial':'within_estimate'
    }
  } else requireMatch(estimate===null)
  requireMatch(status===budget.comparison)
  return status
}

export async function verifyPlanningFile(file) {
  requireMatch(file && file.size>0 && file.size<=2*1024*1024)
  const raw = new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer())
  const pair=JSON.parse(raw)
  // Only accept our original download form, including unique field names.
  requireMatch(JSON.stringify(pair,null,2)===raw && Object.keys(pair).length===2)
  const {environment:e,preflight:r}=pair
  requireMatch(e.schema==='utt.environment/1' && r.schema==='utt.preflight/1')
  await Promise.all([checkDigest(e),checkDigest(r)])
  const {plan}=e, p=r.proposal
  requireMatch(r.plan_sha256===e.sha256 && same(e.links,r.links) && e.platform===r.platform &&
    e.source===r.source && e.simulated===r.simulated &&
    ((e.simulated===true && e.source==='fixture_plan') || (e.simulated===false && e.source==='directory_plan')))
  requireMatch([e,r].every(x=>x.can_apply===false && x.research_eligible===false) &&
    r.status==='blocked' && r.verified_live===false && r.submitted===false && plan.submitted===false &&
    plan.model_verified===false && e.hardware.actual===null && p.actual===null && p.mapping_verified===false)
  const routes={registry:'new_resource',artifact:'new_resource',existing_service:'reuse',unspecified:'undecided'}
  requireMatch(Object.hasOwn(routes,e.model.source) && r.model_source===e.model.source &&
    p.route===routes[r.model_source] && plan.row===r.row && plan.catalog_key_sha256===p.catalog_key_sha256 &&
    same(plan.checks,r.directory_checks) && same(plan.minimums,p.filters) &&
    same(e.hardware.requirements,p.requirements) && same(plan.deployment_steps,r.deployment_steps))
  requireMatch(same(r.checks.platform_only,plan.platform_only) &&
    same([...r.checks.current,...r.checks.platform_only,...r.checks.directory_only].sort(), [...r.blockers].sort()))
  if (p.route==='new_resource') {
    requireMatch(same(p.adapter_fields,{resource_type:null,gpu_selection:plan.accelerator,
      gpu_count:e.hardware.requirements.gpu_count,runtime_minutes:plan.minutes}))
  } else requireMatch(p.adapter_fields===null && p.candidates.length===0)
  checkBudgetReasons(r, checkCost(e,r,p.route))
  return {simulated:e.simulated, row:plan.row, route:p.route}
}
