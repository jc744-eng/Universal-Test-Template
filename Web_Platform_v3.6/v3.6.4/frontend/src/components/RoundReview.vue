<template>
  <div v-if="report && (report.headline || report.repeat || report.quality?.total || canRepeat || report.reference_attempt)" class="review-panel">
  <details
    :key="(report.reference_attempt || '') + '/' + (report.attempt || '')"
    class="round" :class="{ attention: report.needs_review || report.repeat?.state === 'different' }"
    data-testid="round-review">
    <summary class="conclusion">
      <span class="signal" aria-hidden="true">{{ report.needs_review || report.repeat?.state === 'different' ? '!' : 'i' }}</span>
      <strong role="status" data-testid="round-headline">{{ story.title }}</strong>
      <span class="handle"><span class="closed-text">{{ report.verdict === 'first' && !report.quality?.total && !tools?.some(t => t.survived) ? '查看详情' : '查看说明' }}</span><span class="open-text">收起</span></span>
    </summary>
    <div class="explanation" data-testid="round-explanation">
      <p v-if="selected && story.change" class="prior">{{ story.change }}</p>
      <p v-if="story.finding?.file" class="focus-file">
        <b v-if="story.finding.test">{{ story.finding.test }}</b>
        {{ story.finding.file }}<template v-if="story.finding.line"> 第 {{ story.finding.line }} 行</template>
      </p>
      <p v-if="story.reason">{{ story.reason }}</p>
      <p v-if="report.reviewed_diff" class="mark">这次跑的是人工修改过的测试，和模型原稿不同。</p>
      <p v-if="story.advice"><b>建议</b>　{{ story.advice }}</p>
      <p v-if="selected && parameterNote" class="tuning" data-testid="round-tuning">{{ parameterNote }}</p>
      <div v-if="!selected" class="tools">
        <button type="button" class="btn btn-sm" data-testid="round-inspect" @click="$emit('inspect', story.location)">{{ story.location ? '查看这行代码' : '查看测试代码' }}</button>
        <button v-if="canRepeat" type="button" class="btn btn-sm" :disabled="busy" @click="$emit('repeat')"
          data-testid="round-repeat">用相同测试再跑一次</button>
      </div>
      <details v-if="selected || !report.reference_attempt" class="evidence" data-testid="round-evidence">
        <summary>{{ report.reference_attempt ? '查看逐条结果、参数和运行编号' : '查看运行细节' }}</summary>
        <p v-if="!report.reference_attempt" class="small muted">本次没有可对照的执行记录，无法判断用例在两轮之间的变化。</p>
        <p v-if="report.reference_attempt" class="small muted">
          {{ selected ? '所选基准' : report.reference_kind === 'parent' ? '上次运行' : report.reference_kind === 'previous' ? '同一实验' : '基线运行' }}
          {{ report.reference_attempt }} → {{ report.attempt }}
        </p>
        <ul v-if="badges.length" class="badges">
          <li v-for="item in badges" :key="item.key">{{ item.label }} <b :class="{ unknown: item.unknown }">{{ item.text }}</b></li>
        </ul>

        <p v-if="report.generation_changes?.length">生成配置变动 · {{ report.generation_changes.join('、') }}</p>
        <div v-for="p in report.parameters" :key="p.key" class="param" data-testid="round-param">
          <b>{{ p.label }}</b>
          <span>配置 {{ pairText(p.configured) }}</span>
          <span>请求 {{ pairText(p.request) }}</span>
          <span>确认 {{ pairText(p.confirmed) }}</span>
          <strong>{{ p.status }}</strong>
        </div>

        <div v-if="matched" class="summary" data-testid="round-transitions">
          <span>原通过 <b>{{ delta.before_passed }}</b></span>
          <span>仍通过 <b>{{ count('still_passed') }}</b></span>
          <span :class="{ mark: count('regressed') }">转失败 <b>{{ count('regressed') }}</b></span>
          <span :class="{ mark: count('now_skipped') }">转跳过 <b>{{ count('now_skipped') }}</b></span>
          <span :class="{ mark: count('missing_passed') }">未匹配 <b>{{ count('missing_passed') }}</b></span>
          <span :class="{ mark: count('new_failed') }">新增失败 <b>{{ count('new_failed') }}</b></span>
          <span v-if="count('recovered')">失败转通过 <b>{{ count('recovered') }}</b></span>
          <span v-if="count('remaining_failed')" class="mark">仍失败 <b>{{ count('remaining_failed') }}</b></span>
        </div>
        <p v-if="report.conditions?.length" class="mark">{{ report.conditions.join('。') }} 请勿直接判断优劣。</p>


        <div v-if="report.repeat" class="repeat" data-testid="repeat-result">
          <strong>{{ repeatText(report.repeat) }}</strong>
          <span v-if="report.repeat.attempt"> 对照执行 {{ report.repeat.attempt }}</span>
          <p v-if="report.repeat.state === 'different'">
            <span v-for="row in repeatedChanges" :key="row.key">{{ row.label }} {{ row.count }}
              <code v-for="ex in row.examples.slice(0,3)" :key="ex.id">{{ ex.name }}</code>
            </span>
          </p>
        </div>

        <template v-if="report.reference_attempt">
          <p v-if="report.file_delta?.state === 'matched'">
            执行文件保留 {{ report.file_delta.kept }} · 修改 {{ report.file_delta.modified }} ·
            新增 {{ report.file_delta.added }} · 缺失 {{ report.file_delta.removed }}
            <code v-for="(item,index) in report.file_delta.examples" :key="index">{{ item.name }} {{ changeNames[item.kind] }}</code>
          </p>
          <p v-if="report.metrics?.length" class="metrics">
            <span v-for="item in report.metrics" :key="item.key">
              {{ item.label }} <b>{{ ratio(item.before) }} → {{ ratio(item.after) }}</b>
            </span>
          </p>
          <p class="muted small">“主要指标”包括测试结果计数和可比的覆盖率。变异率和缺陷检出率单独列出。覆盖率一样也可能测了不同位置。</p>
          <div v-for="axis in report.gap_delta" :key="axis.key" class="gap-row">
            <p><b>{{ axis.key === 'line' ? '行' : '分支' }}覆盖缺口</b> · 新出现 {{ axis.appeared.count }} · 不再出现 {{ axis.disappeared.count }} · 仍存在 {{ axis.remain }}</p>
            <template v-for="key in ['appeared', 'disappeared']" :key="key">
              <p v-if="axis[key].examples?.length">
                {{ key === 'appeared' ? '新出现' : '不再出现' }}
                <code v-for="(item,i) in axis[key].examples" :key="i">{{ item.file }} · {{ item.line }} 行{{ item.target != null ? ' → ' + item.target : '' }}</code>
              </p>
            </template>
          </div>
          <p v-if="!report.gap_delta?.length" class="small muted">没有可逐位置核对的覆盖缺口证据。</p>
          <p v-if="matched" class="muted small">
            仅核对生成后测试阶段实际收集的全部用例，可能含项目自带测试。依据模块、文件、类名与用例名匹配。同名用例可能改过输入。
            每组最多列出 12 条，参数已隐藏，用短编号区分。
          </p>
          <dl v-if="matched">
            <template v-for="row in rows" :key="row.key">
              <dt>{{ row.label }} {{ row.count }}</dt>
              <dd><code v-for="ex in row.examples" :key="ex.id">{{ ex.name }} · {{ ex.id }}</code></dd>
            </template>
          </dl>
          <p v-else>{{ delta?.reason || '没有可核对的逐例证据。' }}</p>
        </template>
        <TestFindings :quality="report.quality" open />
      </details>
    </div>
  </details>
  <button v-if="against && !selected" type="button" class="btn btn-sm compare-link" data-testid="round-against" @click="$emit('compare')">{{ against }} <span aria-hidden="true">→</span></button>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import TestFindings from './TestFindings.vue'
import { transitions, evidenceLabels, pairText, repeatText, explainRound } from '../utils/roundReview'

const props = defineProps({ report: Object, selected: Boolean, against: String, positive: Boolean, canRepeat: Boolean, busy: Boolean, executed: Array, tools: Array })
defineEmits(['inspect', 'repeat', 'compare'])
const story = computed(() => explainRound(props.report, { selected: props.selected, positive: props.positive, executed: props.executed, tools: props.tools }))
const parameterNote = computed(() => (props.report?.parameters || []).map(p => {
  const pair = p.configured
  if (!Array.isArray(pair) || pair.length !== 2 || !pair.every(Number.isFinite) || pair[0] === pair[1]) return ''
  const request = p.request
  const confirmed = p.confirmed
  const label = p.label + '从 ' + pair[0] + ' 调到 ' + pair[1] + '。'
  if (request?.[1] !== pair[1]) return label + '请检查实际发出的参数。'
  if (confirmed?.[1] === pair[1]) return label + '服务端已确认新值。'
  return label + (Number.isFinite(confirmed?.[1]) ? '服务端返回的值不同。' : '已发送，服务端没有确认新值。')
}).filter(Boolean).join(' '))
const delta = computed(() => props.report?.case_delta)
const matched = computed(() => delta.value?.state === 'matched')
const badges = computed(() => evidenceLabels(props.report))
const rows = computed(() => transitions(delta.value))
const repeatedChanges = computed(() => transitions(props.report?.repeat?.case_delta).filter(
  r => !['still_passed', 'previously_skipped'].includes(r.key)))
const count = key => delta.value?.groups?.[key]?.count ?? '未核实'
const ratio = val => Array.isArray(val) ? val.join('/') : '未测得'
const changeNames = { modified: '修改', added: '新增', removed: '缺失' }
</script>

<style scoped>
.review-panel { display:flex; align-items:flex-start; min-width:0; gap:8px; margin-bottom:14px; flex-wrap:wrap; }
.compare-link { min-height:42px; align-self:flex-start; margin-top:3px; color:var(--primary,#2454c2); }
@media(max-width:680px) { .review-panel { display:block; } .compare-link { margin:7px 0 0; width:100%; } }
.round {
  flex:1 1 390px;
  --tone: #234ca4;
  --tint: #f1f6ff;
  --line: #d5e4fd;
  border: 1px solid var(--line); border-radius: 10px; background: var(--surface);
  margin: 0; min-width: 0; color: var(--text,#182840);
  font-size: 14px; line-height: 1.65; overflow-wrap: anywhere;
}
.round.attention { --tone: #874108; --tint: #fff8eb; --line: #f2d7a2; }
.conclusion {
  display: flex; align-items: center; gap: 10px; list-style: none;
  cursor: pointer; padding: 12px 15px; color: var(--tone);
  background: var(--tint); border-radius: 10px;
}
.conclusion::-webkit-details-marker { display:none; }
.round[open] > .conclusion { border-radius:10px 10px 0 0; }
.conclusion:focus-visible,.evidence summary:focus-visible { outline: 2px solid var(--primary,#2460d5); outline-offset: 3px; }
.signal { width: 20px; height:20px; display:grid; place-items:center; font-size:14px; line-height:1; flex:none; border:1.5px solid currentColor; border-radius:50%; font-weight:700; }
.conclusion strong { flex: 1; font-weight: 600; font-size:15px; }
.handle { font-size: 13px; display:flex; align-items:center; flex:none; gap: 8px; }
.handle::after { content:''; width:7px; height:7px; border:solid currentColor; border-width:0 1.5px 1.5px 0; transform:translateY(-2px) rotate(45deg); }
.round[open] > .conclusion .handle::after { transform:translateY(2px) rotate(225deg); }
.round:not([open]) .open-text, .round[open] .closed-text { display:none; }
.conclusion:hover .handle { text-decoration:underline; }
.explanation { padding: 11px 16px 12px 45px; }
.explanation p { margin: 4px 0; }
.prior { font-variant-numeric:tabular-nums; }
.focus-file, .tuning { color:var(--text-secondary,#475569); font-size:13px; }
.focus-file b { font-family: ui-monospace, Consolas, monospace; margin-right:5px; color:var(--text,#1d3050); }
.tools, .badges, .summary, .param, .metrics {
  display: flex; align-items: center; flex-wrap: wrap; gap: 6px 14px;
}
.tools { gap: 8px; margin: 11px 0; }
.evidence { font-size: 13px; padding-top: 8px; margin-top: 10px; border-top: 1px solid var(--border); }
.evidence summary { cursor: pointer; font-weight: 500; color:var(--el-color-primary-dark-2); }
.badges { margin: 8px 0 0; padding: 0; list-style: none; gap: 5px 8px; }
.badges li { background: var(--surface-subtle); padding: 2px 8px; border-radius: 5px; font-size: 12px; }
.badges b { color: var(--el-color-primary-dark-2); margin-left: 3px; }
.badges b.unknown { color: #475569; }
.param, .summary, .repeat { margin-top: 9px; font-variant-numeric:tabular-nums; }
.summary b { font-size: 15px; margin-left: 2px; }
.mark, .param strong { color: #92400e; }
.round dl { display:grid; grid-template-columns:max-content minmax(0,1fr); gap:6px 10px; margin:9px 0; }
.round dd { margin: 0; }
.round code { display:inline-block; max-width:100%; margin:1px 6px 1px 0; white-space:normal; font-size:12px; background:var(--surface-subtle); padding:0 4px; }
@media(max-width:600px) {
  .round dl { display:block; }
  .round dt { margin-top: 6px; }
  .conclusion { padding:10px; gap:8px; }
  .conclusion strong { font-size:14px; }
  .signal { display:none; }
  .handle { font-size:12px; gap:6px; }
  .explanation { padding:8px 10px 12px; }
}
</style>
