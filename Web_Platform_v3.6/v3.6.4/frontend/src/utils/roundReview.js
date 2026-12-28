import { mutationSkipReason, mutationReadout } from './mutation.js'

// Each detail load starts a new set of overrides. A missing limit needs input,
// whereas an explicit zero disables defect injection.
export function experimentActions(run) {
  return {
    defect_limit: '', defect_seed: '', times: 3, sample_variant: '', baseline: '',
    sample_defect_limit: run?.defect_limit ?? '',
  }
}

const categories = [
  ['regressed', '原通过转失败'], ['new_failed', '新增失败'],
  ['missing_passed', '原通过未匹配'], ['now_skipped', '原通过转跳过'],
  ['remaining_failed', '仍失败'], ['failed_to_skipped', '原失败转跳过'],
  ['missing_other', '其他未匹配'], ['skipped_to_failed', '跳过转失败'],
  ['recovered', '原失败转通过'], ['still_passed', '仍通过'],
  ['new_passed', '新增通过'], ['new_skipped', '新增跳过'],
  ['skipped_to_passed', '跳过转通过'], ['previously_skipped', '仍跳过'],
]

export function transitions(delta) {
  if (delta?.state !== 'matched') return []
  return categories.flatMap(([key, label]) => {
    const row = delta.groups?.[key]
    return row?.count > 0 ? [{ key, label, count: row.count, examples: row.examples || [] }] : []
  })
}


function verifiedCounts(run) {
  const counts = run?.test_counts || run?.metrics?.test_counts
  const audit = run?.test_count_audit || {}
  const state = run?.metric_states?.tests
  if (!counts || (state && !['measured', 'zero'].includes(state))
      || audit.partial || audit.conflicts?.length) return null
  const { passed, total, failed, errors, skipped } = counts
  if (![passed, total, failed, errors, skipped].every(n => Number.isSafeInteger(n) && n >= 0)
      || !total || total !== passed + failed + errors + skipped) return null
  return counts
}

export function matchesOutcome(run,filter) {
  if (!run?.attempt) return false
  if (filter==='tests:review') return !!(run.saved_review_required || run.round_review?.needs_review)
  if (filter==='mutation:skipped') return !!mutationSkipReason(run)
  if (filter==='mutation:measured') return ['measured','zero'].includes(run.metric_states?.mutation) &&
    Array.isArray(run.mutation_tools) && run.mutation_tools.some(t=>t && mutationReadout(t).value.endsWith('%'))
  const c=verifiedCounts(run)
  if (!c) return false
  if (filter==='tests:failed') return c.failed+c.errors>0
  if (filter==='tests:skipped') return c.skipped>0
  return filter==='tests:passed' && c.passed===c.total
}

export function outcomeHint(run) {
  if (run?.status !== 'finished') return null
  const counts=verifiedCounts(run)
  if (!counts) return { text: '结果信息不完整', short:'信息不全', tone: 'pill-warning' }
  const { failed, errors, skipped } = counts
  if (failed + errors) return { text: '未通过 ' + (failed + errors), tone: 'pill-danger' }
  if (skipped) return { text: '跳过 ' + skipped, tone: 'pill-warning' }
  if (run.round_review?.needs_review || run.saved_review_required || run.listing?.saved_review_required) {
    const verdict=run.round_review?.verdict
    const label=run.saved_review_label || run.listing?.saved_review_label
    const [text,short]=verdict==='risk' || label==='执行稿需核对' ? ['请检查测试内容','待复查']
      : verdict==='incomparable' ? ['测试条件不同','条件不同']
      : run.round_review?.repeat?.state==='different' ? ['复测结果变了','复测有变'] : ['请查看结果说明','待复查']
    return { text,short,tone:'pill-warning' }
  }
  return null
}

export function sourceIsOnRight(selected, runs) {
  if (selected.length !== 2 || selected[0] === selected[1]) return false
  const [left, right] = selected.map(name => runs.find(row => row.name === name))
  if (!left || !right) return false
  const parent = left.organization?.source_name
  if (parent) return parent === right.name
  if (left.organization?.source_number != null && right.organization?.number != null)
    return left.organization.source_number === right.organization.number
  return left.baseline_experiment === right.name
}

export function evidenceLabels(report) {
  if (!report?.reference_attempt) return []
  const badge = (key, label, yes = '相同', no = '已变') => ({
    key, label, text: report[key] === true ? yes : report[key] === false ? no : '未核实',
    unknown: typeof report[key] !== 'boolean',
  })
  return [
    badge('same_prompt', '提示词'),
    ...('same_reply' in report || 'same_generated_pair' in report
      ? [badge('same_reply', '模型回复'), badge('same_generated_pair', '两轮生成稿')]
      : []),
    badge('same_generated', '新生成稿与上次执行稿'),
    badge('same_tests', '两轮执行稿'),
    badge('same_cases', '逐例结果'),
    badge('same_metrics', '主要指标', '持平', '已变'),
  ]
}

export function pairText(values) {
  return Array.isArray(values) && values.length === 2
    ? values.map(v => typeof v === 'number' && Number.isFinite(v) ? v : '未核实').join(' → ')
    : '未核实'
}

export function repeatText(repeat) {
  if (!repeat) return ''
  if (repeat.state === 'different') return '同稿复测出现不同结果。请排查环境、执行顺序、时间和随机性。'
  if (repeat.state === 'equal') return '同稿两次逐例结果一致。两次观察无法证明长期稳定。'
  return '缺少可比的原始记录，无法判断同稿复测是否一致。'
}

// Keep the source text in the existing read-only code viewer. A finding points
// to a basename, so two matching paths must never silently select the first.
export function findingLocation(item, files) {
  if (!item?.file || !Number.isSafeInteger(item.line) || item.line < 1 ||
      ['removed', 'file_removed', 'parent_missing', 'unreadable'].includes(item.code) ||
      !Array.isArray(files)) return null
  const matches = files.filter(f => typeof f?.path === 'string' && f.path.split(/[\\/]/).pop() === item.file)
  if (matches.length !== 1) return null
  const f = matches[0]
  if (f.preview_only || typeof f.content !== 'string' || !f.content.split(/\r\n?|\n/,item.line)[item.line-1]?.trim()) return null
  return { path:f.path, line:item.line }
}

const risks = {
  relaxed: ['检查条件放宽了', '原来只接受一个答案，现在可能连错误答案也会通过。', '按需求确认正确答案，再试一个错误答案，看测试能不能发现它。'],
  self_compare: ['有条测试把结果和它自己比较', '两边用的是同一个值，算错了也可能相等。', '根据需求单独写出预期结果。'],
  constant: ['有条测试可能一直会通过', '检查用的是固定值，程序返回什么可能都不影响结果。', '让测试检查程序的实际输出。'],
  same_call: ['有条测试用同一个方法算答案和预期', '同样的错误可能出现两次，比较时仍会相等。', '若要验证正确性，请用独立样例给出答案。'],
  empty: ['有条测试没有实际检查', '测试内容为空，运行成功也无法说明功能正常。', '补上输入、调用和预期结果。'],
  swallowed: ['有条测试可能忽略了报错', '捕获错误后继续执行，失败可能没有被记下来。', '只接受预期的错误，让其他错误正常上报。'],
  duplicate: ['有几条测试的代码一样', '不同的用例名可能在检查同一件事。', '核实输入是否不同，再决定是否需要保留。'],
  shadowed: ['同名测试可能覆盖了之前的测试', '前面的测试可能没运行。', '把测试分开命名，再看两条是否都执行了。'],
  unreachable: ['有条测试可能没执行到检查那一步', '代码提前返回，后面的检查可能被跳过了。', '确认返回位置和实际执行路径。'],
  removed: ['有条原来的测试找不到了', '它可能被删除或改名。', '先查看前后的测试文件，确认原来的场景仍有测试。'],
  file_removed: ['有份原来的测试文件找不到了', '当前运行的文件中没有它。', '检查文件是否被改名、移动或遗漏。'],
  skip: ['有条测试可能被跳过了', '代码中出现了跳过或预期失败的标记。', '在执行记录里确认这条测试是否真的运行了。'],
  unchecked: ['有条测试可能只运行了代码', '没找到直接判断结果的语句，检查也可能写在辅助函数里。', '确认错误答案是否会让测试失败。'],
}

const integer = n => Number.isSafeInteger(n) && n >= 0
function changeText(delta, left, right) {
  if (!delta || ![delta.before,delta.after,delta.before_passed,delta.after_passed].every(integer) ||
      delta.before_passed > delta.before || delta.after_passed > delta.after || !delta.before || !delta.after) return ''
  return left + '通过 ' + delta.before_passed + '/' + delta.before + '，' +
    right + '通过 ' + delta.after_passed + '/' + delta.after + '。'
}

// This text is explanatory only. Verdict, measurements and export identifiers
// remain the ones produced by the engine. Never infer cause from a green score.
function positiveCheck(r,executed) {
  if (!Array.isArray(r?.quality?.findings)) return false
  const f = r.quality.findings.find(item => item?.code === 'relaxed')
  const location = findingLocation(f,executed)
  if (!location) return false
  const line = executed.find(f => f.path === location.path).content.split(/\r\n?|\n/,location.line)[location.line-1]
  // Accept one complete predicate. Never copy literals from the report into a title.
  return /^\s*assert\s+[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*(?:\([\w., \t]*\))?\s*>\s*0\s*$/.test(line)
}

// Runtime transitions and static hints have independent sort orders. Only point
// into the executed file when the displayed transition has one unambiguous match.
function caseFinding(delta, key, quality, files) {
  const findings = quality?.findings
  if (!Array.isArray(findings) || quality.total !== findings.length) return null
  const group = delta?.groups?.[key]
  if (group?.count !== 1 || !Array.isArray(group.examples) || group.examples.length !== 1) return null
  const name = group.examples[0]?.name
  if (typeof name !== 'string' || !name.trim() || name === '用例') return null
  // Reports omit parameter values and may cap each category. A passing namesake
  // in another file or an omitted example prevents attribution by display name.
  let occurrences = 0
  for (const bucket of Object.values(delta.groups)) {
    if (!Array.isArray(bucket?.examples) || bucket.examples.length !== bucket.count) return null
    for (const item of bucket.examples) {
      if (typeof item?.name !== 'string' || !item.name.trim()) return null
      if (item.name === name && ++occurrences > 1) return null
    }
  }
  const matches = findings.filter(f => f?.test === name)
  const location = matches.length === 1 && findingLocation(matches[0], files)
  if (!location) return null
  // An uncollected helper can also define the test. A name alone is then
  // insufficient even when all visible runtime groups are disjoint.
  if (location.path.endsWith('.py')) {
    let definitions = 0
    for (const file of files) {
      if (!file?.path?.endsWith('.py')) continue
      if (file.preview_only || typeof file.content !== 'string') return null
      for (const match of file.content.matchAll(/^[ \t]*(?:async[ \t]+)?def[ \t]+([^\s(]+)[ \t]*\(/gm)) {
        if (match[1] !== name) continue
        if (file.path !== location.path || ++definitions > 1) return null
      }
    }
    if (definitions !== 1) return null
  }
  return matches[0]
}

export function explainRound(report, { selected=false, executed=[], tools=[], positive=false }={}) {
  const r = report || {}
  const d = r.case_delta?.state === 'matched' ? r.case_delta : null
  const count = key => integer(d?.groups?.[key]?.count) ? d.groups[key].count : 0
  const left = selected ? '左侧' : r.reference_kind === 'baseline' ? '基线' : '上次'
  const right = selected ? '右侧' : '这次'
  const change = changeText(d,left,right)
  const all = change && d.after === d.after_passed ? (selected ? '右侧 ' : '') + d.after + ' 条测试都通过了，但' : ''
  const list = Array.isArray(r.quality?.findings) ? r.quality.findings : []
  const risk = Object.keys(risks).find(k => list.some(item => item?.code === k) || r.quality?.counts?.[k] > 0)
  const qualityFinding = (risk ? list.find(f => f?.code === risk) : list.find(f => f?.line) || list[0]) || null
  const build = (title,reason,advice,finding=null,staticOnly=false) => ({
    title, reason: finding && !staticOnly ? reason + ' 定位依据为同名用例的静态提示，实际执行位置请核对日志。' : reason,
    advice, change, qualityFinding, finding, location:findingLocation(finding,executed),
  })
  const focus = key => caseFinding(d, key, r.quality, executed)
  const reg = count('regressed'), extra = count('new_failed')
  const missing = count('missing_passed') + count('missing_other')
  const skipped = count('now_skipped') + count('failed_to_skipped')
  const sameFailures = count('remaining_failed')
  const recovered = count('recovered')
  if (r.verdict === 'incomparable') return build('两次测试的条件不同，暂时不能判断哪次更好',
    r.conditions?.join('、') || '测试的项目或范围发生了变化。', '先把两边的条件调成一致，再比较。')
  if (r.verdict === 'unverified_generation') return build('还不能确认新生成的测试有没有跑',
    '现有报告不能区分新测试与项目自带的测试。', '检查测试目录和实际运行的用例。')
  if (r.verdict === 'unknown') return build('记录不完整，还不能判断变化',
    d?.state ? r.conditions?.join('、') : r.case_delta?.reason || '没有找到两次都能对上的记录。', '先看运行日志和原始报告。')
  if (r.repeat?.state === 'different') return build('同一份测试再跑一次，结果变了',
    '运行的测试代码相同，有用例的结果不同。', '先检查环境、执行顺序、时间和随机数，再复跑确认。')
  if (reg) return build(reg+' 条测试从通过变为失败'+(extra ? '，另有 '+extra+' 条新测试失败' : ''),
    '同名的测试可能改过输入或预期结果。', '先看原来通过的测试改了哪里，再查程序和运行环境。', focus('regressed'))
  if (missing) return build('有 '+missing+' 条原来的测试没找到匹配项',
    '用例可能改名、被移除，或不在这次的运行范围内。', '先确认这些场景仍有测试，再比较通过率。')
  if (skipped) return build('有 '+skipped+' 条原来的测试'+right+'跳过了',
    '跳过的测试没有给出新的通过结果。','检查运行条件和跳过标记。',
    skipped === 1 ? focus(count('now_skipped') ? 'now_skipped' : 'failed_to_skipped') : null)
  if (extra) return build('新增的测试中有 '+extra+' 条没通过',
    '这里单独统计新出现的测试。', '先按需求核实输入和预期答案，再判断程序有没有问题。', focus('new_failed'))
  if (count('skipped_to_failed')) return build(left+'跳过的测试，'+right+'没通过',
    '原先没有通过记录。', '先查看之前跳过的原因，再检查错误详情。', focus('skipped_to_failed'))
  if (sameFailures) return build(sameFailures+' 条测试两次都没通过',
    '两次没通过的测试名称相同，输入和预期值可能有改动。'+(risk ? '另有代码检查提示，详见测试文件。' : ''),'对照两次报错，按需求检查预期结果。', focus('remaining_failed'))
  if (risk) {
    let [title, reason, advice] = risks[risk]
    if (risk === 'relaxed' && (positive || positiveCheck(r,executed))) {
      title = '有一条只检查结果是否大于 0'
      reason = '原来要求结果等于预期值，现在只要大于 0 就行。比如返回 1 或 2，这条检查都会通过。'
      advice = '按需求确认正确答案，再让测试检查结果是否等于它。'
    }
    return build(all+title,reason,advice,qualityFinding,true)
  }
  if (r.verdict === 'different_outcome') return build('同一份测试，两次结果不同',
    '测试代码相同，有用例的结果变了。', '检查运行环境和执行顺序，再复跑一次。')
  if (r.verdict === 'moved') return build('覆盖率没变，但没测到的位置变了',
    '有些地方这次测到了，另一些地方这次没测到。','展开详细对比，优先补上这次漏掉的部分。')
  if (r.verdict === 'same_metrics') return build(r.same_cases === false
    ? '通过数和覆盖率没变，但有些测试的结果变了' : '测试代码改了，通过数和覆盖率没变',
    '两份测试可能用不同的输入得到相同分数。', '检查有没有测到以前没测的场景。')
  if (r.verdict === 'unchanged') return build(Array.isArray(r.parameters) && r.parameters.some(p => p.key === 'temperature' && p.configured?.length===2 &&
      p.configured.every(Number.isFinite) && p.configured[0]!==p.configured[1])
      ? '设置的温度变了，测试代码、通过数和覆盖率没变' : '测试代码、通过数和覆盖情况没变',
    r.same_reply === false ? '模型的回复变了，实际跑的测试代码相同。' :
    r.same_reply === true ? '两次模型回复相同，实际跑的测试也相同。' : '两次实际跑的测试、逐条结果和主要指标都相同。',
    '想测试新场景，可以给出具体输入和期望结果。')
  if (recovered) return build(recovered+' 条原来没通过的测试，'+right+'通过了',
    r.quality?.changed ? '测试代码也改过，暂时不能说明程序已经修好。' : '同名测试的结果从失败变成了通过。',
    '对照需求检查预期值，确认仍在测试同一个场景。', focus('recovered'))
  const added = count('new_passed')
  if (added && change && d.before === d.before_passed && count('still_passed') === d.before &&
      d.after === d.before + added && d.after_passed === d.after)
    return build('原有 '+d.before+' 条测试仍通过，新增 '+added+' 条也通过了',
      '按名称匹配，原来的测试都还在。','可以再看新增测试覆盖了哪些场景。')
  if (r.repeat?.state === 'equal') return build('同一份测试，两次结果相同','目前这两次的逐条结果一致。','需要判断稳定性时，可以多跑几次。')
  if (r.verdict === 'first' && Array.isArray(tools) && tools.length===1 && integer(tools[0]?.survived) && tools[0].survived>0) {
    return build('有 '+tools[0].survived+' 个代码改动没被测试发现',
      '变异工具故意改了代码，改动后测试仍然通过。有些改动可能不影响实际结果。', '在实践 2 核对变异明细，优先补测会改变结果的输入。')
  }
  if (r.verdict === 'first') return build('首次运行，已保存这次结果','还没有其他结果可比。','可以用同一份测试再跑一次。')
  return build(r.headline || '查看这次测试的结果',r.quality?.total ? '有些测试代码需要再看一下。' : '',r.action || '')
}

export function feedbackPlan(feedback, form) {
  if (!feedback) return ''
  if (feedback.read_only_reason) return '只能查看这次记录，暂时无法继续改进'
  if (feedback.repair_mode) return '先修正没通过的测试'
  const amount = (kind,limit) => {
    const total=feedback[kind+'_gap_count'], start=feedback[kind+'_start'] ?? 0
    if (!integer(total) || !integer(start) || start>=total) return 0
    return Math.min(total-start, limit==null || limit==='' ? total : integer(limit) ? limit : 0)
  }
  const cov=amount('coverage',form.evidence_page_size), mut=amount('mutation',form.mutation_page_size)
  if (!cov && !mut && feedback.mutation_report?.total > 0 && feedback.mutation_gap_count===0)
    return '有 '+feedback.mutation_report.total+' 个变异缺口，缺少可定位的明细'
  const goals=[]
  if (cov) goals.push(cov+' 处未覆盖的行或分支')
  if (mut && !cov) return '让模型补写测试，检查这 '+mut+' 处代码改动'
  if (mut) goals.push(mut+' 处变异测试发现的遗漏')
  return goals.length ? '请模型补测 '+goals.join('、') : '还没有选中要补测的内容'
}

// The normal comparison endpoint resolves names to the latest attempts.
// Keep only the report's own comparison facts in this tab, never test contents.
export function comparisonLink(detail, directory) {
  const r = detail?.round_review
  const names = [r?.reference_experiment, detail?.name]
  const attempts = [r?.reference_attempt, detail?.attempt]
  if (!directory || !r || r.attempt !== detail.attempt ||
      ![...names,...attempts].every(value => typeof value === 'string' && value.trim())) return null
  const sameExperiment = names[0] === names[1]
  if (sameExperiment && attempts[0] === attempts[1]) return null
  const positive = positiveCheck(r,detail.executed_tests)
  return { names, attempts, directory, sameExperiment, report:r, positive }
}

export function matchesReport(link, data) {
  const pair = data?.pairwise
  const r = pair?.round_review
  return !!link && !link.sameExperiment && data?.runs_dir === link.directory &&
    data.experiments?.length === 2 && data.experiments.every((row,i) =>
      row?.name === link.names[i] && row?.attempt === link.attempts[i]) &&
    !pair?.error && pair?.base === link.names[0] && pair?.target === link.names[1] &&
    r?.reference_attempt === link.attempts[0] && r?.attempt === link.attempts[1]
}

export function comparisonHighlights(report) {
  const d=report?.case_delta
  if (d?.state !== 'matched' || ['incomparable','unknown','unverified_generation'].includes(report.verdict)) return []
  const stats = []
  for (const [key,label] of [['regressed','原来通过，现在失败'],['now_skipped','改为跳过'],
    ['missing_passed','原来通过，现在没找到'],['remaining_failed','两次都失败'],
    ['new_failed','新增失败'],['recovered','失败转通过'],['new_passed','新增通过'],
    ['new_skipped','新增跳过'],['still_passed','两次都通过']]) {
    const count=d.groups?.[key]?.count
    if (integer(count) && count>0) stats.push(label+' '+count+' 条')
  }
  return stats
}

// Match Python len(str), including supplementary characters in mutation logs.
export function promptChars(text) {
  let n = 0
  for (const _ of text ?? '') n++
  return n
}

export function aggregateHasAttempts(status, experiments) {
  if (typeof status === 'boolean') return status
  return (experiments || []).some(item => Boolean(item?.attempt))
}

export function baselineValue(original, key) {
  if (!original) return '—'
  const value = original.resolved?.[key]
  if (key === 'context_files' && value == null) return '自动附带'
  return displayValue(value)
}

export function displayValue(v) {
  if (v === null || v === undefined) return 'null'
  if (Array.isArray(v)) return v.join(', ') || '[]'
  const s = String(v)
  return s.length > 120 ? s.slice(0, 117) + '…' : s
}
