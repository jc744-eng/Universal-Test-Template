import test from 'node:test'
import assert from 'node:assert/strict'
import { scopeLabel } from '../frontend/src/utils/caseCounts.js'

test('present the execution scope, including generated-only, without guessing from counts', () => {
  assert.equal(scopeLabel({ test_scope: 'generated_only' }), '仅生成文件')
  assert.equal(scopeLabel({ metrics: { test_scope: 'all' } }), '按项目命令')
  assert.equal(scopeLabel({ execution_summary: { test_scope: 'generated_only' } }), '仅生成文件')
  assert.equal(scopeLabel({ test_scope: 'unknown', test_counts: { total: 2 } }), '范围未核实')
  assert.equal(scopeLabel(null), '范围未核实')
})

import { promptChars, evidenceLabels, pairText, transitions, repeatText, outcomeHint, sourceIsOnRight } from '../frontend/src/utils/roundReview.js'

test('warns when the selected parent is on the right without reordering the choices', () => {
  const rows = [{ name: 'base', organization: { number: 1 } },
    { name: 'child', organization: { source_name: 'base' } },
    { name: 'third', organization: { source_number: 1 } },
    { name: 'older', baseline_experiment: 'base' }]
  for (const name of ['child', 'third', 'older']) {
    const selected = [name, 'base']
    assert.equal(sourceIsOnRight(selected, rows), true)
    assert.deepEqual(selected, [name, 'base'])
    assert.equal(sourceIsOnRight(['base', name], rows), false)
  }
  assert.equal(sourceIsOnRight(['missing', 'base'], rows), false)
  assert.equal(sourceIsOnRight(['child', 'third', 'base'], rows), false)
})

test('distinguishes unchanged metrics from new inputs and unknown prompt', () => {
  const labels = evidenceLabels({ reference_attempt: 'old', same_metrics: true, same_tests: false })
  assert.deepEqual(labels.map(x => x.text), ['未核实', '未核实', '已变', '未核实', '持平'])
  assert.deepEqual(evidenceLabels({}), [])
})

test('confirmed zero versus missing request', () => {
  assert.equal(pairText([0, 0.7]), '0 → 0.7')
  assert.equal(pairText([null, 0]), '未核实 → 0')
  assert.equal(pairText([0, Infinity]), '0 → 未核实')
})

test('prior regressions have priority over net growth', () => {
  const groups = { still_passed: { count: 3 }, new_failed: { count: 2 }, regressed: { count: 1 } }
  assert.deepEqual(transitions({ state: 'matched', groups }).map(x => x.count), [1, 2, 3])
  assert.deepEqual(transitions({ state: 'unavailable', groups }), [])
  assert.match(repeatText({ state: 'equal' }), /无法证明/)
  assert.match(repeatText({ state: 'different' }), /不同结果/)
})

test('finishing a job is distinct from a suite passing', () => {
  const run = (counts, extra = {}) => outcomeHint({ status: 'finished', test_counts: counts, ...extra })
  const ok = { total: 4, passed: 4, failed: 0, errors: 0, skipped: 0 }
  assert.equal(run(ok), null)
  assert.equal(run({ ...ok, passed: 1, failed: 2, errors: 1 }).text, '未通过 3')
  assert.equal(run({ ...ok, passed: 3, skipped: 1 }).text, '跳过 1')
  assert.equal(run({ ...ok, passed: -1 }).text, '结果信息不完整')
  assert.equal(run(null).text, '结果信息不完整')
  assert.equal(run(ok, { saved_review_required: true }).text, '请查看结果说明')
  assert.equal(run(ok, { round_review:{needs_review:true, verdict:'risk'} }).text,'请检查测试内容')
  assert.equal(run(ok, { test_count_audit: { partial: true } }).text, '结果信息不完整')
})

test('separates reply text, extracted tests and the previous executable draft', () => {
  const report = { reference_attempt: 'old', same_generated_pair: true, same_reply: false,
    same_generated: false, same_tests: true, same_metrics: null }
  const badges = Object.fromEntries(evidenceLabels(report).map(v => [v.key, v]))
  assert.equal(badges.same_reply.label, '模型回复')
  assert.equal(badges.same_reply.text, '已变')
  assert.equal(badges.same_generated_pair.label, '两轮生成稿')
  assert.equal(badges.same_generated_pair.text, '相同')
  assert.equal(badges.same_generated.text, '已变')
  assert.equal(badges.same_tests.text, '相同')
  assert.equal(badges.same_metrics.text, '未核实')
  assert.ok(evidenceLabels({ ...report, same_reply: null }).find(v => v.key === 'same_reply').unknown)
})

import { explainRound, findingLocation, feedbackPlan } from '../frontend/src/utils/roundReview.js'

const relaxed = {code:'relaxed',file:'test_seats.py',line:2,test:'test_partial'}
const files = [{path:'tests/test_seats.py',content:'def test_partial():\n    assert remaining(5, 2) > 0\n'}]
const matched = {
  state:'matched', before:2, before_passed:1, after:2, after_passed:2,
  groups:{still_passed:{count:1}, recovered:{count:1}}
}
const revised = {verdict:'risk', reference_kind:'parent', reference_attempt:'private-id',
  quality:{total:2, counts:{changed:1,relaxed:1},findings:[{...relaxed,code:'changed'},relaxed]},
  case_delta:matched}
test('plain result gives the risk first, with one example and an actionable check',()=>{
  const v=explainRound(revised,{executed:files})
  assert.match(v.title,/2 条.*通过.*只检查.*大于 0/)
  assert.match(v.reason,/大于 0/)
  assert.match(v.advice,/正确|预期/)
  assert.equal(v.finding,relaxed)
  assert.ok(!JSON.stringify(v).includes('private-id'))
  assert.ok(!JSON.stringify(v).includes('remaining(5'))
  assert.match(v.change,/1.*2.*2.*2/)
})
test('regressions and additions are separate, reversed comparisons are not chronological',()=>{
  const delta={...matched,after:4,after_passed:1,groups:{regressed:{count:1},new_failed:{count:2}}}
  const v=explainRound({verdict:'regression',case_delta:delta},{selected:true})
  assert.match(v.title,/1 条.*通过变为失败.*2 条/)
  assert.doesNotMatch(v.title+v.change,/上次|上轮|上一次|上一轮/)
  assert.match(v.change,/左侧.*右侧/)
})
test('no unsupported inference when tasks or counts cannot be compared',()=>{
  for(const verdict of ['unknown','incomparable','unverified_generation']){
    const v=explainRound({...revised,verdict,case_delta:{state:'unavailable'}})
    assert.doesNotMatch(v.title,/都通过|0 条|提升|退步/)
    assert.equal(v.change,'')
  }
  const missing=explainRound({verdict:'changed',case_delta:{...matched,after_passed:null}})
  assert.doesNotMatch(missing.title+missing.change,/都通过|0 条|undefined|null/)
})
test('unchanged tests and changed code with equal scores have distinct explanations',()=>{
  const v=['unchanged','same_metrics','moved','different_outcome'].map(verdict=>explainRound({verdict}).title)
  assert.equal(new Set(v).size,4)
  assert.match(v[0],/相同|没变/)
  assert.match(v[1],/测试.*改|测试.*变/)
  assert.match(v[2],/位置|代码行|覆盖到/)
  assert.match(v[3],/相同|同一/)
})
test('only point at verified line positions in a single untruncated executed file',()=>{
  assert.deepEqual(findingLocation(relaxed,files),{path:files[0].path,line:2})
  for(const candidate of [[...files,{...files[0],path:'other/test_seats.py'}],
    [{...files[0],preview_only:true}],[],[{...files[0],content:'only line'}]]){
    assert.equal(findingLocation(relaxed,candidate),null)
    assert.doesNotMatch(explainRound(revised,{executed:candidate}).reason,/大于 0/)
  }
  for (const line of [-1,0,1.2,'2',9]) assert.equal(findingLocation({...relaxed,line},files),null)
  assert.equal(findingLocation({...relaxed,code:'removed'},files),null)
})
test('feedback explains repair, supplementation, missing evidence, and a disabled batch',()=>{
  const f={repair_mode:false,coverage_gap_count:9,mutation_gap_count:3,coverage_start:2,mutation_start:1}
  assert.match(feedbackPlan({...f,repair_mode:true},{}),/先.*(失败|没通过)/)
  assert.match(feedbackPlan(f,{evidence_page_size:3,mutation_page_size:0}),/3.*(行|分支|覆盖)/)
  assert.match(feedbackPlan(f,{evidence_page_size:'',mutation_page_size:''}),/7.*2/)
  assert.doesNotMatch(feedbackPlan(f,{evidence_page_size:0,mutation_page_size:0}),/补充 0/)
  assert.match(feedbackPlan({...f,read_only_reason:'x'},{}),/无法|只能/)
})

import { resultRate, mutationReadout, defectReadout } from '../frontend/src/utils/mutation.js'

test('a real zero is not missing, disabled, skipped, or an empty denominator',()=>{
  assert.equal(resultRate(0),'0.0%')
  assert.equal(resultRate('83.33'),'83.3%')
  for(const bad of [' ',null,'',undefined,NaN,Infinity,-1,101,false,[],{}]) assert.equal(resultRate(bad),'')
  const {value,note}=mutationReadout({killed:10,survived:2,effective_rate:83.33,total:12})
  assert.equal(value,'83.3%')
  assert.match(note,/10.*12/)
  assert.equal(mutationReadout({killed:0,survived:4,effective_rate:0}).value,'0.0%')
  assert.doesNotMatch(mutationReadout({killed:0,survived:0,effective_rate:0}).value,/%/)
  assert.doesNotMatch(mutationReadout({killed:2,survived:3,effective_rate:100}).value,/%/)
  assert.doesNotMatch(mutationReadout({killed:2,survived:3,effective_rate:40,effective_denominator:9}).value,/%/)
  assert.match(mutationReadout({effective_rate:23.3}).note,/分母/)
})
test('use only judged defects and show any unjudged ones separately',()=>{
  const data=defectReadout({detected:2,judged:3,injected:4,rate:66.67})
  assert.equal(data.value,'66.7%')
  assert.match(data.note,/2.*3.*1/)
  assert.equal(defectReadout({detected:0,judged:3,injected:3,rate:0}).value,'0.0%')
  for (const f of [{detected:0,judged:0,rate:0},{detected:3,judged:2,rate:83},{detected:3,judged:3,rate:78}])
    assert.doesNotMatch(defectReadout(f).value,/%/)
})
test('first-run explanation can point to surviving changes without merging tools',()=>{
  const r={verdict:'first'}
  const tool={tool:'mutmut',killed:10,survived:2,effective_rate:83.33}
  const v=explainRound(r,{tools:[tool]})
  assert.match(v.title,/2 个.*没/)
  assert.doesNotMatch(explainRound(r,{tools:[tool,tool]}).title,/4 个/)
  assert.doesNotMatch(explainRound({verdict:'unchanged'}).title,/结果都没变/)
})

import { comparisonLink, matchesReport, comparisonHighlights } from '../frontend/src/utils/roundReview.js'
import { mutationReason, mutationPair } from '../frontend/src/utils/mutation.js'

const sourcePair = {name:'B',attempt:'ab',round_review:{...revised,attempt:'ab',reference_experiment:'A',reference_attempt:'aa'}}
const link = comparisonLink(sourcePair, 'space')
const pair = {experiments:[{name:'A',attempt:'aa'},{name:'B',attempt:'ab'}],runs_dir:'space',
  pairwise:{base:'A',target:'B',round_review:{attempt:'ab',reference_attempt:'aa'}}}

test('link orders original attempts and refuses to replace either with a rerun or a different workspace',()=>{
  assert.deepEqual(link.names,['A','B'])
  assert.deepEqual(link.attempts,['aa','ab'])
  assert.equal(matchesReport(link,pair),true)
  for (const patch of [{runs_dir:'other'},{pairwise:null},{pairwise:{error:'missing'}},
      {experiments:[...pair.experiments].reverse()},{experiments:pair.experiments.map(x=>({...x,attempt:'ac'}))},
      {pairwise:{...pair.pairwise,round_review:{attempt:'ab',reference_attempt:'ac'}}}])
    assert.equal(matchesReport(link,{...pair,...patch}),false)
  assert.equal(comparisonLink({...sourcePair,attempt:'new'},'space'),null)
  assert.equal(comparisonLink({...sourcePair,round_review:{...sourcePair.round_review,reference_experiment:''}},'space'),null)
  assert.equal(comparisonLink({name:'A',attempt:'ab',round_review:{...sourcePair.round_review,reference_kind:'previous'}},'space').sameExperiment,true)
})
test('keep the previous passes and count new passes separately',()=>{
  const d={state:'matched',before:3,before_passed:3,after:4,after_passed:4,groups:{still_passed:{count:3},new_passed:{count:1}}}
  const v={verdict:'changed',case_delta:d}
  assert.match(explainRound(v).title,/3 条.*通过.*1 条.*通过/)
  assert.match(comparisonHighlights(v).join(' '),/新增.*1/)
  assert.doesNotMatch(explainRound({...v,case_delta:{...d,state:'unknown'}}).title,/新增.*1/)
})
test('explain why mutation testing did not run without guessing from a newer config',()=>{
  const run={metric_states:{mutation:'not_executed'},run_json:{mutation_command:['run']},execution_summary:{settings:{mutation_command:[]}}}
  assert.match(mutationReason(run),/设置.*命令/)
  assert.doesNotMatch(mutationReason({...run,run_json:{mutation_command:[]},execution_summary:{settings:{}}}),/设置.*命令/)
  assert.match(mutationReason({...run,metric_states:{mutation:'execution_failed'},stages:[{key:'mutation',diagnosis:'超时'}]}),/超时/)
  assert.match(mutationReason({...run,metric_states:{mutation:'not_executed'},stages:[{key:'mutation',detail:'未执行'}],execution_summary:{settings:{}}}),/未记录|没有记录/)
  assert.equal(mutationReason({...run,metric_states:{mutation:'zero'}}),'')
  const previous={attempt:'old',metric_states:{mutation:'not_executed'},listing:{attempt:'old',mutation_command_empty:true}}
  assert.match(mutationReason(previous),/没有设置/)
  assert.doesNotMatch(mutationReason({...previous,attempt:'new'}),/没有设置/)
  const skip={...run,stages:[{key:'mutation',status:'已跳过'}],test_counts:{failed:4}}
  assert.match(mutationReason(skip),/4 条测试失败/)
  const legacy={mutation_skipped:true,test_counts:{failed:1,skipped:1},metric_states:{mutation:'not_executed'}}
  assert.equal(mutationReason(legacy),'1 条测试失败')
  assert.equal(mutationReason({...legacy,mutation_skipped:false}),'报告未记录原因，请查看执行日志')
})
test('only show two verified mutation measurements, including zero, with a common basis',()=>{
  const t={effective_rate:50,killed:1,survived:1,total:2,timeout:0,undetermined:0,effective_denominator:2}
  const row=(v={})=>({mutation_tools:{mutmut:{...t,...v}},metric_states:{mutation:'measured'}})
  const r={verdict:'changed',execution_context:{state:'matched'}}
  assert.match(mutationPair(r,[row({killed:0,survived:2,effective_rate:0}),row()]),/0\.0%.*0\/2.*50\.0%.*1\/2/)
  for (const other of [row({timeout:1}),row({effective_denominator:1}),row({total:3}),row({effective_rate:24}),row({effective_rate:null}),
    row({undetermined:1}),{...row(),metric_states:{mutation:'partial'}},{...row(),mutation_tools:{other:t}}])
    assert.equal(mutationPair(r,[row(),other]),'')
  assert.equal(mutationPair({...r,verdict:'incomparable'},[row(),row()]),'')
  assert.equal(mutationPair({},[row(),row()]),'')
})

import { pairTable, resultTable } from '../frontend/src/utils/mutation.js'
test('a table compares like measurements and preserves differences in an old skipped attempt',()=>{
  const review={verdict:'regression',execution_context:{state:'matched'},metrics:[{key:'line',before:[1,2],after:[2,2]}]}
  const row={attempt:'a',test_counts:{total:4,passed:4,failed:0,skipped:0,errors:0,pass_rate:100},
      coverage_unit:'line',line_total:2,line_covered:1,metric_states:{tests:'measured',line_coverage:'measured',mutation:'not_executed'},mutation_command_empty:true}
  const next={...row,line_covered:2,test_counts:{...row.test_counts,passed:2,failed:1,skipped:1,pass_rate:50},
    listing:{attempt:'a',mutation_skipped:true,test_counts:{failed:1,skipped:1},metric_states:row.metric_states}}
  const lines=pairTable([row,next],review,s=>s||'—')
  assert.equal(lines.find(l=>l.key==='line').diff,'+50.0 个百分点')
  assert.equal(lines.find(l=>l.key==='failed').diff,'+1 条')
  assert.deepEqual(lines.find(l=>l.key==='mutation:').cells.map(c=>c.note),['没有设置变异测试命令','1 条测试失败'])
  assert.ok(pairTable([row,next],{...review,verdict:'incomparable'},String).every(l=>l.diff==='—'))
  assert.equal(pairTable([row,{...next,line_total:5}],review,String).find(l=>l.key==='line').diff,'—')
  assert.equal(pairTable([row,{...next,coverage_unit:'statement'}],review,String).find(l=>l.key==='line').diff,'—')
})

import { mutationBrief } from '../frontend/src/utils/mutation.js'
test('compact outcomes use recorded causes for the selected attempt only',()=>{
  const row={attempt:'r1',metric_states:{mutation:'not_executed'},mutation_skipped:true,metrics:{test_counts:{failed:2,errors:1,skipped:1}}}
  assert.equal(mutationReason(row),'2 条测试失败，1 条测试出错')
  assert.equal(mutationBrief(row),'测试未通过，跳过变异')
  const other={...row,mutation_skipped:false}
  assert.equal(mutationBrief(other),'变异未记录原因')
  assert.equal(mutationBrief({...other,mutation_command_empty:true}),'未设变异命令')
  assert.equal(mutationBrief({...other,attempt:'r2',listing:row}),'变异未记录原因')
  const full={...row,listing:row, stages:[{key:'mutation',status:'已跳过',detail:'用户中止本轮'}]}
  assert.equal(mutationReason(full),'用户中止本轮')
  assert.equal(mutationBrief(full),'变异已跳过')
  assert.equal(mutationBrief({...row,attempt:''}),'')
})
test('list distinguishes measured zero, unknown, conflicts and multiple mutation tools',()=>{
  const tool={tool:'sample',killed:0,survived:10,effective_rate:0}
  const row={attempt:'r1',mutation_tools:[tool],metric_states:{mutation:'zero'}}
  assert.equal(mutationBrief(row),'变异率 0.0%')
  assert.equal(mutationBrief({...row,mutation_tools:[tool,{...tool,tool:'other'}]}),'2 种变异工具')
  assert.equal(mutationBrief({...row,mutation_tools:[{...tool,effective_rate:90}]}),'变异率需核实')
  assert.equal(mutationBrief({...row,metric_states:{mutation:'partial'}}),'变异数据不完整')
})

import { matchesOutcome } from '../frontend/src/utils/roundReview.js'
test('filter actual test results separately from job completion',()=>{
  const tc={total:3,passed:3,failed:0,errors:0,skipped:0}
  const row={status:'finished',attempt:'a1',metrics:{test_counts:tc},metric_states:{tests:'measured'}}
  assert.equal(matchesOutcome(row,'tests:passed'),true)
  for (const sample of [{...row,test_count_audit:{partial:true}}, {...row,metric_states:{tests:'stale'}},
      {...row,attempt:''},{...row,test_counts:{...tc,passed:0,total:0}},{...row,test_counts:{...tc,errors:1}}]) {
    assert.equal(matchesOutcome(sample,'tests:passed'),false)
    assert.equal(matchesOutcome(sample,'tests:failed'),false)
  }
  const broken={...row,test_counts:{...tc,passed:1,errors:1,skipped:1}}
  assert.equal(matchesOutcome(broken,'tests:passed'),false)
  assert.equal(matchesOutcome(broken,'tests:failed'),true)
  assert.equal(matchesOutcome(broken,'tests:skipped'),true)
  assert.equal(matchesOutcome({...row,saved_review_required:true},'tests:review'),true)
  assert.equal(matchesOutcome({...broken,mutation_command_empty:true},'mutation:skipped'),false)
  assert.equal(matchesOutcome({...broken,mutation_skipped:true},'mutation:skipped'),true)
  const done={...row,metric_states:{mutation:'zero'},mutation_tools:[{killed:0,survived:3,effective_rate:0}]}
  assert.equal(matchesOutcome(done,'mutation:measured'),true)
  assert.equal(matchesOutcome({...done,mutation_tools:[{killed:0,survived:3,effective_rate:90}]},'mutation:measured'),false)
})
test('recurring failed tests take priority over secondary static hints',()=>{
  const review={verdict:'risk',case_delta:{state:'matched',groups:{remaining_failed:{count:1}}},
    quality:{counts:{empty:1},findings:[{code:'empty',file:'test_example.py',line:2}]}}
  const result=explainRound(review,{selected:true})
  assert.match(result.title,/1 条测试两次都没通过/)
  assert.equal(result.qualityFinding.line,2)
  assert.equal(result.finding,null)
  assert.equal(result.location,null)
})

test('compare judged defects only for the same sample and a verified denominator',()=>{
  const sample='a'.repeat(64)
  const row={metric_states:{defect_injection:'measured'},defect_sample_sha256:sample,
    defect_counts:{judged:3,injected:4,detected:2},defect_rate:66.67}
  const next={...row,defect_counts:{judged:3,injected:4,detected:3},defect_rate:100}
  const review={verdict:'changed',execution_context:{state:'matched'}}
  const line=second=>pairTable([row,second],review,String).find(r=>r.key==='defect')
  assert.equal(line(next).diff,'+33.3 个百分点')
  assert.equal(line(next).cells[0].note,'2/3 · 1 个未判定')
  assert.equal(line({...next,defect_counts:{}}).diff,'—')
  assert.equal(line({...next,defect_sample_sha256:'b'.repeat(64)}).diff,'—')
  assert.equal(line({...next,defect_counts:{judged:4,injected:4,detected:4}}).diff,'—')
  assert.equal(line({...next,defect_rate:50}).cells[1].text,'需核实')
  assert.equal(line({...next,defect_rate:50}).diff,'—')
})


test('several selected experiments keep every result in order and never offer a pair delta', () => {
  const counts={passed:2,failed:0,errors:0,skipped:0,total:2,pass_rate:100}
  const source={coverage_unit:'line',line_covered:2,line_total:3,metric_states:{tests:'measured',line_coverage:'measured',
    mutation:'not_executed',defect_injection:'disabled'},test_counts:counts,mutation_command_empty:true,
    test_count_audit:{generated_case_counts:{...counts,passed:1,total:1}}}
  const measured={...source,metric_states:{...source.metric_states,defect_injection:'measured'},
    defect_counts:{detected:1,judged:2,injected:2},defect_rate:50,defect_sample_sha256:'a'.repeat(64)}
  const runs=[source,measured,{...measured,line_covered:1,coverage_unit:'statement',test_counts:{...counts,passed:1,failed:1,pass_rate:50},
    mutation_skipped:true}]
  const pair={verdict:'changed',execution_context:{state:'matched'},metrics:[{key:'line',before:[2,3],after:[2,3]}]}
  const table=resultTable(runs,pair,String)
  assert.ok(table.length>=7 && table.every(r=>r.cells.length===3 && r.diff==='—'))
  assert.deepEqual(table.find(r=>r.key==='passed').cells.map(c=>c.text),['2','2','1'])
  assert.deepEqual(table.find(r=>r.key==='tests').cells.map(c=>c.note),Array(3).fill('其中生成 1 条'))
  assert.deepEqual(table.find(r=>r.key==='line').cells.map(c=>c.note),['行 2/3','行 2/3','语句 1/3'])
  assert.deepEqual(table.find(r=>r.key==='mutation:').cells.map(c=>c.note),
    ['没有设置变异测试命令','没有设置变异测试命令','1 条测试失败'])
  assert.deepEqual(pairTable(runs,pair,String),[])
  assert.deepEqual(resultTable([],null,String),[])
  assert.deepEqual(resultTable([source,null,source],null,String),[])
})

test('a generated count is reported only when supported by the measured suite', () => {
  const counts={passed:2,failed:0,errors:0,skipped:0,total:2,pass_rate:100}
  const row={metric_states:{tests:'measured'},test_counts:counts}
  const examples=[
    {...row,test_count_audit:{generated_case_counts:{...counts,passed:3}}},
    {...row,test_count_audit:{generated_case_counts:counts,partial:true}},
    {...row,test_count_audit:{generated_case_counts:counts,conflicts:['x']}},
    row,
    {...row,test_count_audit:{generated_case_counts:{...counts,passed:0,total:0}}}
  ]
  const line=resultTable(examples,null,String).find(r=>r.key==='tests')
  assert.deepEqual(line.cells.map(c=>c.note),['','','','','其中生成 0 条'])
  assert.equal(resultTable([row],null,String)[0].cells[0].text,'2')
})

import * as feedbackMetrics from '../frontend/src/utils/mutation.js'

const feedbackFor = (changes={}) => ({experiment:'example',attempt:'a',mutation_available:false,mutation_gap_count:0,...changes})
const listedRun = (changes={}) => ({name:'example',attempt:'a',test_counts:{failed:1,skipped:1},
  mutation_skipped:true,metric_states:{mutation:'not_executed'},...changes})

test('missing mutation tool is identifiable in the list, detail and practice 2', () => {
  const reason='变异测试阶段证据不可用（变异工具不可用，退出码 1）'
  const row=listedRun({mutation_skipped:false,metric_states:{mutation:'execution_failed'},metric_details:{mutation:{reason}}})
  assert.match(mutationBrief(row),/未找到变异工具/)
  assert.match(mutationReason(row),/未找到变异工具/)
  assert.match(feedbackMetrics.feedbackMutationText(feedbackFor(),row),/未找到变异工具/)
  assert.equal(mutationReason({...row,metric_states:{mutation:'zero'}}),'')
  const detail={...row,stages:[{key:'mutation',diagnosis:'超时'}]}
  assert.match(mutationReason(detail),/超时/)
  detail.stages[0].diagnosis='变异工具不可用'
  detail.metric_details={mutation:{reason:'超时'}}
  assert.match(mutationReason(detail),/未找到变异工具/)
})
test('practice 2 gives the recorded reason for skipping mutation, including test errors', () => {
  assert.equal(feedbackMetrics.feedbackMutationText(feedbackFor(),listedRun()), '已跳过（1 条测试失败）')
  assert.equal(feedbackMetrics.feedbackMutationText(feedbackFor(),listedRun({test_counts:{failed:2,errors:1}})), '已跳过（2 条测试失败，1 条测试出错）')
})
test('practice 2 does not infer a skip from repair mode or a failing test', () => {
  const view=feedbackFor({repair_mode:true})
  assert.equal(feedbackMetrics.feedbackMutationText(view,listedRun({mutation_skipped:false,mutation_command_empty:true})), '未执行（没有设置变异测试命令）')
  assert.doesNotMatch(feedbackMetrics.feedbackMutationText(view,listedRun({mutation_skipped:false})),/失败|已跳过|设置变异测试命令|^0/)
})
test('practice 2 never borrows a mutation reason from a newer attempt or different experiment', () => {
  for (const other of [listedRun({attempt:'b'}),listedRun({name:'elsewhere'}),listedRun({attempt:null}),null]) {
    const value=feedbackMetrics.feedbackMutationText(feedbackFor(),other)
    assert.match(value,/重新读取|本次运行/)
    assert.doesNotMatch(value,/失败|已跳过|^0/)
  }
  assert.doesNotMatch(feedbackMetrics.feedbackMutationText({},{}),/失败|已跳过|^0/)
})
test('practice 2 preserves the count of selected evidence including an actual zero', () => {
  for (const n of [0,2,125]) {
    const sample=feedbackFor({mutation_available:true,mutation_gap_count:n,mutation_report:{total:n,survived:n,no_coverage:0}})
    assert.equal(feedbackMetrics.feedbackMutationText(sample,listedRun({attempt:'b'})),n+' 个')
  }
  const missing=feedbackFor({mutation_available:true,mutation_gap_count:null})
  assert.doesNotMatch(feedbackMetrics.feedbackMutationText(missing,listedRun()),/0 个|已跳过/)
})
test('practice 2 distinguishes missing reports, interrupted runs and unreadable results', () => {
  for(const [state,expected] of [['parse_error',/无法读取/],['interrupted',/中断/],['disabled',/已关闭/],['measured',/明细/],['zero',/明细/]]) {
    const text=feedbackMetrics.feedbackMutationText(feedbackFor(),listedRun({metric_states:{mutation:state},mutation_skipped:false}))
    assert.match(text,expected)
    assert.doesNotMatch(text,/已跳过|^0 个/)
  }
})
test('missing mutation gaps in a comparison remain different from a measured zero', () => {
  assert.equal(feedbackMetrics.comparedMutationGaps(listedRun()),'已跳过')
  assert.equal(feedbackMetrics.comparedMutationGaps(listedRun({mutation_skipped:false,mutation_command_empty:true})),'未执行')
  assert.equal(feedbackMetrics.comparedMutationGaps({mutation_gaps:0,metric_states:{mutation:'measured'}}),0)
  assert.equal(feedbackMetrics.comparedMutationGaps({metric_states:{mutation:'measured'}}),'缺少明细')
  assert.equal(feedbackMetrics.comparedMutationGaps({metric_states:{mutation:'parse_error'}}),'报告异常')
})

test('an aggregate is not a promise that every mutation can be located', () => {
  const fb = feedbackFor({mutation_available:true,mutation_report:{survived:2,no_coverage:1,total:3}})
  assert.equal(feedbackMetrics.feedbackMutationText(fb), '3 个（缺少逐项明细）')
  assert.match(feedbackPlan(fb,{}), /3.*明细/)
  assert.equal(feedbackMetrics.feedbackMutationText({...fb,mutation_gap_count:1}), '3 个（可定位 1 个）')
  assert.equal(feedbackMetrics.feedbackMutationText({...fb,mutation_gap_count:3}), '3 个')
  assert.match(feedbackMetrics.feedbackMutationText({...fb,mutation_gap_count:4}), /核实/)
  assert.match(feedbackPlan({...fb,coverage_gap_count:4},{}), /4 处未覆盖/)
  assert.match(feedbackPlan({...fb,repair_mode:true},{}), /先修正/)
})
test('a score-only report with missing counts cannot claim zero gaps', () => {
  assert.match(feedbackMetrics.feedbackMutationText(feedbackFor({mutation_available:true,mutation_report:null})),/数量未知/)
  assert.doesNotMatch(feedbackMetrics.feedbackMutationText(feedbackFor({mutation_available:true})),/^0 个/)
  const zero=feedbackFor({mutation_available:true,mutation_report:{survived:0,no_coverage:0,total:0}})
  assert.equal(feedbackMetrics.feedbackMutationText(zero), '0 个')
})

test('practice 2 reports incompatible detail categories even when their sums match', () => {
  const fb=feedbackFor({mutation_available:true,mutation_gap_count:3,survived_count:3,no_coverage_count:0,
    mutation_report:{survived:2,no_coverage:1,total:3}})
  assert.match(feedbackMetrics.feedbackMutationText(fb),/核实/)
})

test('empty previews and ordinary BMP text', () => {
  assert.equal(promptChars(null), 0)
  assert.equal(promptChars(undefined), 0)
  assert.equal(promptChars(''), 0)
  assert.equal(promptChars('测试 123'), 6)
})

test('count Unicode code points, including decomposed text and a joined emoji', () => {
  assert.equal(promptChars('e\u0301'), 2)
  assert.equal(promptChars('👩‍💻'), 3)
  assert.equal(promptChars('𠮷'), 1)
})

test('P2 mutation evidence uses the preflight character count', () => {
  const prompt = '测'.repeat(9459) + '🎉🫥🤔🙁🔇🧙'.repeat(14)
  assert.equal(prompt.length, 9627)
  assert.equal(promptChars(prompt), 9543)
})

import { readFileSync } from 'node:fs'
import * as review from '../frontend/src/utils/roundReview.js'

test('aggregate availability uses the full space before falling back to the current list', () => {
  const sample = [{ attempt: 'run-001' }]
  assert.equal(review.aggregateHasAttempts(true, []), true)
  assert.equal(review.aggregateHasAttempts(false, sample), false)
  assert.equal(review.aggregateHasAttempts(undefined, sample), true)
  assert.equal(review.aggregateHasAttempts(null, [{ attempt: '' }, {}]), false)
  const view = readFileSync(new URL('../frontend/src/components/AggregateView.vue', import.meta.url), 'utf8')
  assert.match(view, /:disabled="!canRun" @click="run"/)
  assert.match(view, /async function run\(\) \{\s*if \(!canRun\.value\) return/)
  assert.match(view, /:disabled="!runsDir \|\| submitting" @click="load"/)
})

test('an unselected baseline differs from explicit null, zero, false and automatic context', () => {
  const selected = { resolved: { temperature: null, count: 0, enabled: false, context_files: null } }
  assert.equal(review.baselineValue(null, 'temperature'), '—')
  assert.equal(review.baselineValue(null, 'context_files'), '—')
  assert.equal(review.baselineValue(selected, 'temperature'), 'null')
  assert.equal(review.baselineValue(selected, 'count'), '0')
  assert.equal(review.baselineValue(selected, 'enabled'), 'false')
  assert.equal(review.baselineValue(selected, 'context_files'), '自动附带')
  assert.equal(review.baselineValue({ resolved: { context_files: [] } }, 'context_files'), '[]')
})

test('explicit editor reset remounts the local catalog with a manual protocol', () => {
  const editor = readFileSync(new URL('../frontend/src/components/ModelManagerView.vue', import.meta.url), 'utf8')
  const catalog = readFileSync(new URL('../frontend/src/components/LocalCatalog.vue', import.meta.url), 'utf8')
  assert.match(editor, /<LocalCatalog\b[^>]*:key="catalogRevision"[^>]*prefix="mp"/)
  assert.match(editor, /function resetEditor\(\) \{\s*catalogRevision\.value\+\+/)
  assert.match(catalog, /const protocol = ref\(''\)/)
  assert.match(catalog, /:disabled="busy \|\| !protocol \|\| !endpoint\?\.trim\(\)"/)
})

const revisionView = readFileSync(new URL('../frontend/src/components/RevisionView.vue', import.meta.url), 'utf8')
const shell = readFileSync(new URL('../frontend/src/App.vue', import.meta.url), 'utf8')

test('practice two preflight uses the submission configuration and excludes cloud credentials', () => {
  const check = revisionView.split('async function checkRevision()')[1].split('async function checkCloud()')[0]
  assert.match(check, /api\.revisePreflight\(selected\.value, revisionPayload\(\)\)/)
  assert.match(revisionView, /api_key: selectedIsAup\.value \? '' : form\.api_key/)
  assert.match(revisionView, /const payload = revisionPayload\(\)[\s\S]*api\.reviseRun\(selected\.value, payload\)/)
  assert.doesNotMatch(check, /reviseRun|localStorage|sessionStorage/)
})

test('practice two labels the credential check and invalidates stale preflight results', () => {
  assert.match(revisionView, /预检只在工作台后端检查配置，不验证密钥是否有效/)
  assert.match(revisionView, /watch\(\[selected, form, \(\) => props.runsDir\], invalidate, \{ deep: true, flush: 'sync' \}\)/)
  assert.match(revisionView, /if \(revision !== id\) return\s+quote\.value = result/)
})

test('workspace picker restores the current option if discard is declined', () => {
  assert.match(shell, /@change="pickWorkspace\(\$event\.target\)"/)
  assert.match(shell, /if \(!confirmWorkspaceExit\(directory\)\) \{\s*picker\.value = runsDir\.value\s*return\s*\}\s*return selectSpace\(directory\)/)
  assert.match(shell, /!hasDraft\.value \|\| !runsDir\.value \|\| directory === runsDir\.value/)
  assert.match(shell, /window\.confirm\('切换实验空间将清空实践 1/)
})

test('protect the baseline draft before creating a different workspace or opening a linked experiment', () => {
  assert.match(shell, /if \(page\.value !== 'practice-1' && !confirmWorkspaceExit\(\)\) return[\s\S]*api\.createWorkspace/)
  assert.match(shell, /if \(!confirmWorkspaceExit\(matches\[0\]\.path\)\) return\s+runsDir\.value = matches\[0\]\.path/)
  assert.match(shell, /selectSpace\(space\.path, page\.value === 'practice-1'\)/)
})

test('opening a different experiment clears pending sample settings and execution overrides', () => {
  const form = review.experimentActions({ defect_limit: 1 })
  Object.assign(form, { defect_limit: 2, defect_seed: 42, times: 4, sample_variant: 'old group', baseline: 'old base' })
  Object.assign(form, review.experimentActions({ defect_limit: 0 }))
  assert.deepEqual(form, {
    defect_limit: '', defect_seed: '', times: 3, sample_variant: '', baseline: '', sample_defect_limit: 0,
  })
})

test('sample defect count belongs to the loaded experiment even if legacy metadata is missing', () => {
  const form = review.experimentActions({ defect_limit: 7 })
  assert.equal(form.sample_defect_limit, 7)
  for (const meta of [{}, null, undefined, { defect_limit: null }]) {
    form.sample_defect_limit = 9
    Object.assign(form, review.experimentActions(meta))
    assert.equal(form.sample_defect_limit, '')
  }
})

test('action defaults are independent of prior visits and never edit saved run metadata', () => {
  const meta = Object.freeze({ defect_limit: 2, baseline: 'parent', variant: 'source', times: 10 })
  const previous = review.experimentActions(meta)
  previous.times = 8
  previous.sample_defect_limit = 42
  const fresh = review.experimentActions(meta)
  assert.deepEqual([fresh.times, fresh.baseline, fresh.sample_variant, fresh.sample_defect_limit], [3, '', '', 2])
  assert.equal(previous.times, 8)
})

test('all detail entry points reset action fields only after accepting the latest response', () => {
  const view = readFileSync(new URL('../frontend/src/components/ExperimentsView.vue', import.meta.url), 'utf8')
  const apply = view.split('function applyDetail(d)')[1].split('async function openDetail')[0]
  assert.match(apply, /Object\.assign\(actionForm, experimentActions\(d\.run_json\)\)/)
  assert.match(view, /if \(token !== detailRequestToken\) return\s+applyDetail\(d\)/)
})

test('archive download uses the selected execution, including a historical original', async () => {
  const { api } = await import('../frontend/src/api.js')
  const attempt = 'run-001-original-20261228-125000'
  const url = new URL(api.downloadZipUrl('计价', '空间 1', attempt), 'http://localhost')
  assert.equal(url.searchParams.get('attempt'), attempt)
  assert.equal(url.searchParams.get('runs_dir'), '空间 1')
  const view = readFileSync(new URL('../frontend/src/components/ExperimentsView.vue', import.meta.url), 'utf8')
  assert.match(view, /api\.downloadZipUrl\(detail\.name, runsDir, selectedAttempt\)/)
})

const sampleCode = [{path:'tests/test_generated.py', content:[
  'from src.tariff import charge', '', 'def test_two():', '    assert charge(2) == 2',
  '', 'def test_five():', '    assert charge(5) == 10',
].join('\n')}]
const changedFive = {code:'changed', test:'test_five', file:'test_generated.py', line:6}
const changedTwo = {...changedFive, test:'test_two', line:3}
function caseExample(key, items, names=['test_two']) {
  return {
    case_delta:{state:'matched', groups:{[key]:{count:1, examples:names.map(name=>({name}))}}},
    quality:{total:items.length, findings:items},
  }
}

test('round focus: a regression follows the case, independent of static finding order', () => {
  for (const items of [[changedFive,changedTwo],[changedTwo,changedFive]]) {
    const story=explainRound(caseExample('regressed',items),{executed:sampleCode})
    assert.match(story.title,/通过变为失败/)
    assert.equal(story.finding, changedTwo)
    assert.deepEqual(story.location,{path:sampleCode[0].path,line:3})
  }
})

test('round focus: a secondary risk is retained separately from the failing test', () => {
  const other={...changedFive,code:'constant'}
  for (const key of ['regressed','new_failed','skipped_to_failed','remaining_failed','now_skipped','failed_to_skipped']) {
    const story=explainRound(caseExample(key,[other,changedTwo]),{executed:sampleCode})
    assert.equal(story.qualityFinding,other)
    assert.equal(story.finding,changedTwo)
    assert.equal(story.location.line,3)
  }
})

test('round focus: never invent a line for missing, truncated or ambiguous evidence', () => {
  for (const items of [[changedFive],[changedTwo,{...changedTwo,line:6}],[{...changedTwo,code:'removed'}]]) {
    const story=explainRound(caseExample('regressed',items),{executed:sampleCode})
    assert.equal(story.finding,null)
    assert.equal(story.location,null)
  }
  for (const names of [[],['test_two','test_two']]) {
    assert.equal(explainRound(caseExample('regressed',[changedTwo],names),{executed:sampleCode}).location,null)
  }
  for (const executed of [[],[...sampleCode,...sampleCode],[{...sampleCode[0],preview_only:true}]]) {
    assert.equal(explainRound(caseExample('regressed',[changedTwo]),{executed}).location,null)
  }
})

test('round focus: uncertain outcomes, missing cases and divergent repeats do not borrow hints', () => {
  const report=caseExample('missing_passed',[changedFive])
  for (const patch of [{},{verdict:'unknown'},{verdict:'incomparable'},{verdict:'unverified_generation'},{repeat:{state:'different'}}]) {
    const story=explainRound({...report,...patch},{executed:sampleCode})
    assert.equal(story.finding,null)
    assert.equal(story.location,null)
  }
})

test('round focus: recovery uses its own case and preserves valid standalone quality links', () => {
  assert.equal(explainRound(caseExample('recovered',[changedFive,changedTwo]),{executed:sampleCode}).location.line,3)
  const risk={...changedFive,code:'constant'}
  const story=explainRound({quality:{findings:[risk]}},{executed:sampleCode})
  assert.equal(story.finding,risk)
  assert.equal(story.location.line,6)
})

test('round focus: a first run without a reference has an explicit explanation', () => {
  const view=readFileSync(new URL('../frontend/src/components/RoundReview.vue',import.meta.url),'utf8')
  assert.match(view,/v-if="!report.reference_attempt"[^>]*>[^<]*没有可对照的执行记录/)
})

test('round identity: a passing namesake cannot locate a regression from another file', () => {
  const report=caseExample('regressed',[changedTwo])
  report.case_delta.groups.still_passed={count:1, examples:[{name:'test_two',id:'other'}]}
  const story=explainRound(report,{executed:sampleCode})
  assert.equal(story.location,null)
  assert.equal(story.finding,null)
  assert.equal(story.qualityFinding,changedTwo)
  assert.match(story.title,/通过变为失败/)
})

test('round identity: truncated case groups and capped static hints are not unique evidence', () => {
  for (const truncated of ['cases','quality']) {
    const report=caseExample('new_failed',[changedTwo])
    if (truncated==='cases') report.case_delta.groups.still_passed={count:13, examples:[]}
    else report.quality.total=41
    assert.equal(explainRound(report,{executed:sampleCode}).location,null)
  }
})

test('round identity: anonymised labels are not case identities', () => {
  const report=caseExample('recovered',[{...changedTwo,test:'用例'}],['用例'])
  assert.equal(explainRound(report,{executed:sampleCode}).location,null)
})

test('round identity: only visible complete groups with distinct names support a code hint', () => {
  const report=caseExample('regressed',[changedTwo])
  report.case_delta.groups.still_passed={count:1,examples:[{name:'test_five'}]}
  const story=explainRound(report,{executed:sampleCode})
  assert.equal(story.location.line,3)
  assert.match(story.reason,/同名.*静态提示/)
  const helper={path:'helpers.py',content:'async def test_two(): pass'}
  assert.equal(explainRound(report,{executed:[...sampleCode,helper]}).location,null)
  report.case_delta.groups.still_passed.examples=[{}]
  assert.equal(explainRound(report,{executed:sampleCode}).location,null)
})
