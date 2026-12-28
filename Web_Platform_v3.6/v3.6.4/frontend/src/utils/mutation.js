import { generatedCases } from './caseCounts.js'

// A tool's measured count may include uncovered mutants. It cannot be
// substituted for the denominator of killed / (killed + survived).
export function mutationBasis(tool) {
  if (!tool) return ''
  const number = n => Number.isSafeInteger(n) && n >= 0
  const denominator = number(tool.effective_denominator) ? tool.effective_denominator
    : (number(tool.killed) && number(tool.survived) ? tool.killed + tool.survived : null)
  const parts = []
  if (number(tool.killed) && number(denominator)) {
    parts.push(denominator ? `杀死 ${tool.killed} / 有效 ${denominator}` : '无有效分母')
  } else if (tool.effective_rate != null) parts.push('未记录分母')
  if (number(tool.total) && tool.total > denominator) parts.push(`共 ${tool.total}`)
  for (const [field, name] of [['timeout', '超时'], ['undetermined', '其他未判定'], ['no_coverage', '未覆盖']]) {
    if (!number(tool[field]) || !tool[field]) continue
    const details = [['工具忽略', tool.other_statuses?.IGNORED], ['可疑', tool.suspicious]]
      .filter(([, value]) => number(value) && value > 0)
    const note = field === 'undetermined' && details.length && details.reduce((n, [, count]) => n + count, 0) <= tool[field]
      ? '（含' + details.map(([label, count]) => label + ' ' + count).join('、') + '）' : ''
    parts.push(`${name} ${tool[field]}${note}`)
  }
  return parts.join(' · ')
}

export function mutationSample(sample) {
  if (!sample?.samples) return ''
  const { samples, inconclusive, denominator_min, denominator_max, missing_denominator } = sample
  const parts = [`${samples} 场`]
  if (denominator_min) {
    parts.push('每场有效分母 ' + (denominator_min === denominator_max
      ? denominator_min : `${denominator_min}–${denominator_max}`))
  }
  if (inconclusive) parts.push(`${inconclusive} 场含超时或未判定项`)
  if (missing_denominator) parts.push(`${missing_denominator} 场未记录分母`)
  return parts.join(' · ')
}

// The report owns the recorded percentage. Counts allow us to validate its
// meaning, not to replace an unavailable, incomplete or inconsistent result.
export function resultRate(value) {
  if (typeof value !== 'number' && (typeof value !== 'string' || !/^\d+(?:\.\d+)?$/.test(value.trim()))) return ''
  const n=Number(value)
  if (!Number.isFinite(n) || n<0 || n>100) return ''
  return n.toFixed(1)+'%'
}
const count = n => Number.isSafeInteger(n) && n >= 0

function ratioDisplay(rate,hits,total) {
  if (count(total) && total === 0) return '未测得'
  const display = resultRate(rate)
  if (display && count(hits) && count(total) &&
      (hits > total || Math.abs(Number(rate)-100*hits/total)>0.050001)) return '需核实'
  return display || '未测得'
}

export function mutationReadout(t) {
  const known=count(t?.killed) && count(t?.survived)
  const sum=known ? t.killed+t.survived : null
  const valid=count(t?.effective_denominator) ? t.effective_denominator : sum
  if (known && valid !== sum) return {value:'需核实',note:'有效变异数与报告不一致'}
  const value=ratioDisplay(t?.effective_rate,t?.killed,valid)
  if (value==='需核实') return {value,note:'百分比与报告计数不一致'}
  const note=mutationBasis(t).replace(/^杀死 (\d+) \/ 有效 (\d+)/,'检出 $1 / $2 个有效变异')
    .replace('无有效分母','没有可计入的变异')
  return {value,note:note || '缺少有效变异计数'}
}

export function defectReadout(d) {
  const value=ratioDisplay(d?.rate,d?.detected,d?.judged)
  const measured=count(d?.judged) && count(d?.detected)
  if (value === '需核实' || (measured && (d.detected>d.judged || (count(d.injected) && d.injected<d.judged))))
    return {value:'需核实',note:'百分比与报告计数不一致'}
  if (!measured) return {value,note:resultRate(d?.rate) ? '未记录可判定的缺陷数' : ''}
  if (!d.judged) return {value,note:'没有可判定的缺陷'}
  const extra=count(d.injected) ? d.injected-d.judged : 0
  const note='检出 '+d.detected+' / '+d.judged+' 个缺陷'+(extra ? ' · 另有 '+extra+' 个未判定' : '')
  return {value,note}
}

// 列表仅有评分卡，旧版评分卡把未执行和已跳过都记为 not_executed。
export function mutationSkipReason(run) {
  if (!run || run.mutation_tools?.length) return ''
  const state = run.metric_states?.mutation
  if (state && state !== 'not_executed' && state !== 'skipped') return ''
  const stages = run.stages || []
  const mutation = stages.find(s => s.key === 'mutation')
  const reason = run.metric_details?.mutation?.reason || ''
  const recordedSkip = mutation
    ? mutation.skipped || mutation.status === '已跳过' || mutation.diagnosis === '已跳过'
    : run.mutation_skipped === true || state === 'skipped' || reason.startsWith('变异测试阶段证据不可用（已跳过') || run.scorecard?.diagnosis?.变异测试 === '已跳过'
  if (!recordedSkip) return ''

  const note = mutation?.detail?.trim()
  if (note && note !== '已跳过' && !note.startsWith('生成后测试未全部通过，跳过变异测试')) return note
  const causes = []
  const baseline = stages.find(s => s.key === 'baseline')
  if (baseline?.diagnosis && !baseline.diagnosis.startsWith('通过')) {
    causes.push(`原项目基线未通过（${baseline.diagnosis}）`)
  } else if (baseline?.exit_code != null && baseline.exit_code !== 0) {
    causes.push(`原项目基线未通过（退出码 ${baseline.exit_code}）`)
  }
  const { failed, errors } = run.test_counts || run.metrics?.test_counts || {}
  if (failed > 0) causes.push(`${failed} 条测试失败`)
  if (errors > 0) causes.push(`${errors} 条测试出错`)
  const test = stages.find(s => s.key === 'test')
  if (!failed && !errors && test?.diagnosis && !test.diagnosis.startsWith('通过')) {
    causes.push(test.diagnosis === '全部跳过' ? '生成后测试全部跳过' : test.diagnosis)
  }
  return causes.join('，') || (note ? '前置测试未通过' : '未记录具体原因，请查看执行阶段与日志')
}

export function mutationReason(run) {
  const state=run?.metric_states?.mutation
  if (['zero','measured'].includes(state)) return ''
  const listing=run?.attempt && run.listing?.attempt===run.attempt ? run.listing : null
  const skipped=mutationSkipReason(run) ||
    (!run?.stages?.some(s=>s.key==='mutation') && (!state || state==='not_executed' || state==='skipped') && mutationSkipReason(listing))
  if (skipped) return skipped
  const stage=run?.stages?.find(s => s.key === 'mutation') ?? run?.execution_summary?.stages?.变异测试
  const detail=run?.metric_details?.mutation
  const notes=[stage?.diagnosis, stage?.detail, detail?.reason].filter(note=>typeof note==='string')
  if (state==='cancelled') return '任务已取消'
  if (state==='interrupted') return '任务中断，未能完成变异测试'
  if (state==='disabled') return '实验设置中已关闭变异测试'
  if (state==='not_applicable') return '当前测试方式不适用'
  if (state==='parse_error') return '无法读取变异报告，请查看执行日志'
  if (state==='timeout') return '变异测试超时，请查看执行日志'
  for (const note of notes) {
    if (/超时|timed out|timeout/i.test(note)) return '变异测试超时，请查看执行日志'
    if (/变异工具不可用|工具未安装|未找到变异工具|找不到可执行文件|命令不存在/.test(note)) return '未找到变异工具，请检查安装和命令'
  }
  if (state==='execution_failed') return '变异命令执行失败，请查看执行日志'
  // A later edit of run.json must not change the explanation of a historical attempt.
  const cmd=run?.execution_summary?.settings?.mutation_command
  const empty=Array.isArray(cmd) ? !cmd.length : run?.mutation_command_empty===true ||
    (run?.attempt && run?.listing?.attempt===run.attempt && run.listing.mutation_command_empty===true)
  if (state==='not_executed' && empty) return '没有设置变异测试命令'
  if (state==='not_executed' || state==='skipped') return '报告未记录原因，请查看执行日志'
  return ''
}

// The feedback snapshot can outlive the selected row, for example after another run.
// Use evidence from the snapshot first and only join by both experiment and attempt.
export function feedbackMutationText(feedback,run) {
  if (feedback?.mutation_available) {
    const located=feedback.mutation_gap_count
    const report=feedback.mutation_report
    if (!count(report?.total)) return count(located) && located ? '总数未知（可定位 '+located+' 个）' : '缺口数量未知'
    if (!count(located)) return report.total+' 个（未记录明细数）'
    if (located > report.total) return '明细多于汇总，请核实'
    if (feedback.survived_count > report.survived || feedback.no_coverage_count > report.no_coverage)
      return '明细与汇总不一致，请核实'
    if (!located && report.total) return report.total+' 个（缺少逐项明细）'
    if (located < report.total) return report.total+' 个（可定位 '+located+' 个）'
    return report.total+' 个'
  }
  if (!feedback?.experiment || !feedback.attempt || feedback.experiment!==run?.name || feedback.attempt!==run.attempt)
    return '无法核对本次运行，请重新读取结果'
  const skipped=mutationSkipReason(run)
  if (skipped) return '已跳过（'+skipped+'）'
  const reason=mutationReason(run)
  if (reason) return reason==='没有设置变异测试命令' ? '未执行（'+reason+'）' : reason
  const state=run.metric_states?.mutation
  return ({partial:'变异报告不完整',stale:'变异报告已过期',inconsistent:'变异记录不一致，请查看执行日志'})[state]
    || '本次运行没有可供补测的变异明细'
}

// The adjacent mutation-rate column gives the full reason. Do not turn a
// missing list of mutants into a numeric zero or a second percentage.
export function comparedMutationGaps(row) {
  if (mutationSkipReason(row)) return '已跳过'
  const state=row?.metric_states?.mutation
  const status=({not_executed:'未执行',skipped:'已跳过',disabled:'已关闭',not_applicable:'不适用',
    execution_failed:'执行失败',cancelled:'已取消',interrupted:'已中断',parse_error:'报告异常',
    inconsistent:'需核实',stale:'已过期'})[state]
  return status || (count(row?.mutation_gaps) ? row.mutation_gaps : '缺少明细')
}

// Summary column in the experiment picker. Preserve missing or disputed values.
export function mutationBrief(run) {
  if (!run?.attempt) return ''
  const state=run.metric_states?.mutation, tools=run.mutation_tools
  if (['measured','zero'].includes(state) && Array.isArray(tools) && tools.length) {
    if (tools.length!==1) return tools.length+' 种变异工具'
    const {value}=mutationReadout(tools[0])
    return value.endsWith('%') ? '变异率 '+value : '变异率'+value
  }
  const why=mutationReason(run)
  if (why==='没有设置变异测试命令') return '未设变异命令'
  if (why.startsWith('未找到变异工具')) return '未找到变异工具'
  if (/^\d+ 条测试(失败|出错)|^原项目基线未通过|^前置测试未通过/.test(why)) return '测试未通过，跳过变异'
  if (/未记录.*原因/.test(why)) return '变异未记录原因'
  if (/超时/.test(why)) return '变异测试超时'
  if (mutationSkipReason(run)) return '变异已跳过'
  return ({partial:'变异数据不完整', execution_failed:'变异执行失败',disabled:'变异已关闭',
    not_applicable:'变异不适用',cancelled:'变异已取消',interrupted:'变异已中断',parse_error:'变异报告异常',
    inconsistent:'变异数据不一致',stale:'变异数据已过期'})[state] || '变异率未测得'
}

// This is an observed pair, not a claim that the mutation sets are identical.
export function mutationPair(review, rows) {
  if (!Array.isArray(rows) || rows.length!==2 || review?.execution_context?.state!=='matched' ||
      !review.verdict || ['incomparable','unknown','unverified_generation'].includes(review.verdict)) return ''
  const names=Object.keys(rows[0]?.mutation_tools || {})
  if (names.length!==1) return ''
  const tool=names[0], observations=[]
  let valid=null
  for (const row of rows) {
    const tools=row?.mutation_tools
    if (!['measured','zero'].includes(row?.metric_states?.mutation) ||
        Object.keys(tools || {}).length!==1 || !Object.prototype.hasOwnProperty.call(tools,tool)) return ''
    const t=tools[tool]
    if (!count(t?.killed) || !count(t?.survived) || t.timeout!==0 || t.undetermined!==0) return ''
    const n=t.killed+t.survived
    const rate=mutationReadout(t).value
    if (!n || t.total!==n || !rate.endsWith('%') || (valid!==null && n!==valid)) return ''
    valid=n
    observations.push(rate+'（'+t.killed+'/'+n+'）')
  }
  return tool+' 变异率 '+observations.join(' → ')
}

// This table is a read-only projection of one ordered server response. The
// guard against a later attempt lives in matchesReport, before rendering.
export function pairTable(rows,review,stateLabel) {
  return Array.isArray(rows) && rows.length===2 ? resultTable(rows,review,stateLabel) : []
}

export function resultTable(rows,review,stateLabel) {
  if (!Array.isArray(rows) || !rows.length || rows.some(r=>!r)) return []
  // A two-run audit must never supply a delta for a longer selection.
  if (rows.length!==2) review=null
  const comparable=review?.execution_context?.state==='matched' && !!review.verdict &&
    !['unknown','incomparable','unverified_generation'].includes(review.verdict)
  const table=[]
  const tested = (r,key) => ['measured','zero'].includes(r.metric_states?.[key])
  const changes = (values,unit='') => {
    if (!comparable || !values.every(v=>Number.isFinite(v))) return '—'
    const diff=values[1]-values[0]
    if (diff===0) return '持平'
    const magnitude=unit===' 个百分点' ? Math.abs(diff).toFixed(1) : String(Math.abs(diff))
    if (Number(magnitude)===0) return '差异小于 0.1'+unit
    return (diff>0?'+':'−')+magnitude+unit
  }
  const line=(key,label,cells,diff='—')=>table.push({key,label,cells,diff})
  const value=(text,note='',tone='')=>({text:String(text),note,tone})
  const counts=rows.map(r=>tested(r,'tests') && r.test_counts && !r.test_count_audit?.partial &&
    !r.test_count_audit?.conflicts?.length && ['total','passed','failed','errors','skipped'].every(k=>count(r.test_counts[k])) &&
    r.test_counts.total===r.test_counts.passed+r.test_counts.failed+r.test_counts.errors+r.test_counts.skipped ? r.test_counts : null)
  const tests=(c,i)=>{
    const row=rows[i]
    if (!c) return value(stateLabel(tested(row,'tests')?'not_measured':row.metric_states?.tests))
    const generated=generatedCases(row)
    const detail=row.test_count_audit?.generated_case_counts
    const valid=generated!=null && generated<=c.total &&
      ['passed','failed','errors','skipped'].every(k=>detail[k]<=c[k])
    return value(c.total,valid?'其中生成 '+generated+' 条':'')
  }
  line('tests','用例数',counts.map(tests),changes(counts.map(c=>c?.total),' 条'))
  line('passed','已通过',counts.map((c,i)=>c?value(c.passed,resultRate(c.pass_rate)):tests(c,i)),changes(counts.map(c=>c?.passed),' 条'))
  for (const [key,label] of [['failed','失败'],['errors','执行错误'],['skipped','跳过']]) {
    if (counts.some(c=>c?.[key]>0)) line(key,label,counts.map((c,i)=>c?value(c[key],'',c[key]?'attention':''):tests(c,i)),changes(counts.map(c=>c?.[key]),' 条'))
  }
  for (const axis of ['line','branch']) {
    const key=axis+'_coverage'
    const fact=review?.metrics?.find(m=>m.key===axis)
    const labels=rows.map(r=>axis==='branch'?'分支':r.coverage_unit==='statement'?'语句':r.coverage_unit==='line'?'行':'覆盖')
    const shared=labels[0]!=='覆盖' && labels.every(label=>label===labels[0])
    const values=[]
    const cells=rows.map((r,i)=>{
      const covered=r[axis+'_covered'],total=r[axis+'_total']
      if (!tested(r,key) || !count(covered) || !count(total) || !total || covered>total)
        return value(stateLabel(tested(r,key)?'not_measured':r.metric_states?.[key]))
      const recorded=fact?.[i===0?'before':'after']
      const percent=100*covered/total
      if (shared && recorded?.[0]===covered && recorded?.[1]===total) values.push(percent)
      return value(resultRate(percent),(shared?'':labels[i]+' ')+covered+'/'+total)
    })
    const sameTotal=rows.length===2 && rows[0][axis+'_total']===rows[1][axis+'_total']
    line(axis,shared?labels[0]+'覆盖率':'代码覆盖率',cells,values.length===2 && sameTotal ? changes(values,' 个百分点') : '—')
  }
  const tools=[...new Set(rows.flatMap(r=>Object.keys(r.mutation_tools||{})))]
  const paired=mutationPair(review,rows)
  for (const tool of tools.length?tools:['']) {
    const cells=rows.map(row=>{
      const skip=mutationSkipReason(row.listing?.attempt===row.attempt && row.listing ? row.listing : row)
      if (skip) return value('已跳过',skip,'attention')
      const t=row.mutation_tools?.[tool]
      if (!tested(row,'mutation')) return value(stateLabel(row.metric_states?.mutation),mutationReason(row))
      if (!t) return value('无此工具结果')
      const result=mutationReadout(t)
      if (!result.value.endsWith('%')) return value(result.value,result.note)
      return value(result.value,paired?t.killed+'/'+(t.killed+t.survived):result.note)
    })
    const delta=paired ? rows[1].mutation_tools[tool].killed-rows[0].mutation_tools[tool].killed : null
    line('mutation:'+tool,tools.length>1 ? '变异率 · '+tool : '变异率',cells,
      delta===null ? '—' : delta===0 ? '持平' : (delta>0?'多':'少')+'检出 '+Math.abs(delta)+' 个')
  }
  const observed=[]
  const defects=rows.map(row=>{
    if (!tested(row,'defect_injection')) return value(stateLabel(row.metric_states?.defect_injection))
    const d=row.defect_counts || {}
    const result=defectReadout({...d,rate:row.defect_rate})
    if (!result.value.endsWith('%')) return value(result.value,result.note,'attention')
    if (!count(d.detected) || !count(d.judged) || !d.judged) return value(result.value,result.note)
    observed.push(100*d.detected/d.judged)
    const ignored=count(d.injected) && d.injected>d.judged ? ' · '+(d.injected-d.judged)+' 个未判定' : ''
    return value(result.value,d.detected+'/'+d.judged+ignored)
  })
  const sameSample=rows.length===2 && observed.length===2 && rows[0].defect_counts.judged===rows[1].defect_counts.judged &&
    /^[0-9a-f]{64}$/.test(rows[0].defect_sample_sha256) && rows[0].defect_sample_sha256===rows[1].defect_sample_sha256
  line('defect','缺陷检出率',defects,sameSample ? changes(observed,' 个百分点') : '—')
  return table
}
