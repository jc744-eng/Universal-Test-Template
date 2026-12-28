<template>
  <div>
    <div v-if="linked" class="card pair-navigation" data-testid="comparison-origin">
      <div class="card-header">
        <div class="pair-title">
          <button type="button" class="btn btn-sm" @click="$emit('open-report', linked.names[1], '', linked.attempts[1])">← 返回报告</button>
          <strong data-testid="comparison-order">{{ pairName(0) }} → {{ pairName(1) }}</strong>
        </div>
        <button class="btn btn-sm" @click="chooseOther">重新选择实验</button>
      </div>
      <p v-if="loading" role="status">正在读取两次运行的结果…</p>
      <template v-if="historyOnly">
        <p class="muted" role="status" data-testid="pair-history">{{ linked.sameExperiment ?
          '这是同一实验的两次运行。' : '当前最新记录与这份报告不匹配，或暂时无法读取。' }}这里只展示原报告保存的对比，未使用后来的结果。</p>
        <RoundReview :report="linked.report" selected :positive="linked.positive" />
        <p class="pair-counts" v-if="highlights.length">{{ highlights.join('　·　') }}</p>
      </template>
    </div>
    <div v-else-if="!data" class="card compare-selection">
      <div class="card-header">
        <h3 class="card-title">选择要对比的实验</h3>
        <div class="inline-row">
          <select v-if="groups.length" class="select" style="width:155px" v-model="groupFilter" aria-label="按实验分组筛选">
            <option :value="null">全部分组</option>
            <option v-for="g in groups" :key="g" :value="g">{{ g }}</option>
            <option value="">未分组</option>
          </select>
          <input class="input" v-model="search" aria-label="搜索要对比的实验" placeholder="编号、名称或模型…" style="width:200px" />
          <label class="btn btn-sm" style="cursor:pointer" data-testid="import-cloud-btn">
            {{ importing ? '导入中…' : '导入云端记录' }}
            <input type="file" accept=".json" style="display:none" :disabled="importing" @change="onImportCloud" />
          </label>
          <button class="btn btn-sm" @click="selected = comparisonOrder(filteredExperiments)">全选当前</button>
          <button class="btn btn-sm" @click="selected = []">清空</button>
          <button class="btn btn-sm btn-primary" :disabled="!selected.length || loading" @click="load">
            {{ loading ? '读取中…' : selected.length === 1 ? '查看结果（1）' : `开始对比（${selected.length}）` }}
          </button>
        </div>
      </div>
      <div v-if="selected.length === 1" class="comparison-direction" data-testid="compare-single" role="status">
        <div>已选 <b>{{ displayRun(selected[0]) }}</b>。再选一个实验看变化，或单独查看和导出这份结果。</div>
      </div>
      <div v-else-if="selected.length === 2" class="comparison-direction" data-testid="compare-direction">
        <div>
          <span>基准 <b>{{ displayRun(selected[0]) }}</b> → 对照 <b>{{ displayRun(selected[1]) }}</b></span>
          <div v-if="reversedOrigin" class="direction-notice" role="status" data-testid="reverse-origin">
            右侧是左侧的来源实验。当前按反向统计新增和缺失，查看改进结果请交换顺序。
          </div>
          <div v-else class="small muted">左边作为参考，右边显示哪些测试新增、缺失或改变了结果。</div>
        </div>
        <button class="btn btn-sm" @click="selected = [...selected].reverse()">交换顺序</button>
      </div>
      <div v-if="!experiments.length" class="empty">当前空间没有实验。</div>
      <div v-else-if="!filteredExperiments.length" class="empty" role="status">没有符合条件的实验，请更换分组或搜索词。</div>
      <div v-else class="compare-picker">
        <label v-for="e in filteredExperiments" :key="e.name" class="compare-item" :class="{ active: selected.includes(e.name) }">
          <input type="checkbox" :value="e.name" v-model="selected" />
          <span class="choice-id">{{ e.organization?.number ? runNumber(e.organization.number) : '—' }}</span>
          <span class="choice-name">
            <strong :title="runLabel(e)">{{ runTitle(e) }}</strong>
            <small class="muted">{{ groupName(e) ? groupName(e)+' · ' : '' }}{{ e.model || '模型未记录' }}</small>
          </span>
          <span class="choice-role" :class="roleClass(e.role_category)">{{ e.role_label }}</span>
          <span class="choice-score" :title="scopeLabel(e)">{{ e.test_counts?.total ? e.test_counts.passed+'/'+e.test_counts.total+' 通过' : e.status_label || e.status }}</span>
          <span class="choice-cover">{{ unitName(e.metrics) }} {{ lineCoverText(e.metrics,e.metric_states?.line_coverage) }}</span>
        </label>
      </div>
      <div v-if="!selected.length" class="muted small" style="margin-top:8px">选两个实验，可以看测试代码、用例结果和指标分别变了什么。</div>
    </div>

    <div v-if="data" class="card comparison-result" :key="data.comparison_sha256">
      <div class="card-header result-heading">
        <h3 class="card-title">{{ data.count <= 2 ? '实验结果' : '对比结果（'+data.count+' 个实验）' }}</h3>
        <div class="btn-row">
          <button v-if="!linked" class="btn btn-sm" @click="chooseOther">重新选择实验</button>
          <details class="export-menu" data-testid="compare-export">
            <summary class="btn btn-sm">导出结果</summary>
            <div>
              <button class="btn btn-sm" @click="downloadComparison('csv')">导出 CSV</button>
              <button class="btn btn-sm" @click="downloadComparison('md')">导出 Markdown</button>
              <button class="btn btn-sm" @click="downloadComparison('json')">导出 JSON</button>
              <small>文件包含实验名称和测试摘要，分享前请检查。</small>
            </div>
          </details>
        </div>
      </div>
      <p v-if="two && reversedOrigin" class="pair-alert" role="status">当前顺序与来源相反。请按表头从左往右看变化。</p>
      <p v-if="data.cross_platform_audit?.mixed_real_and_simulated" class="pair-alert" role="alert">实测与模拟数据混在一起，不能直接比较。</p>
      <div v-if="metricIssues.length" class="alert alert-warning compare-metric-issues">
        <strong>以下指标需要确认</strong>
        <div v-for="item in metricIssues" :key="item.name">{{ item.name }}　{{ item.reason }}</div>
      </div>
      <div v-if="data.pairwise" class="pair-changes" data-testid="pair-changes">
        <div v-if="data.pairwise.error" class="alert alert-warning">{{ data.pairwise.error }}</div>
        <RoundReview v-else :report="data.pairwise.round_review" selected :positive="linked?.positive" />
      </div>
      <template v-if="summaryRows.length">
        <div v-if="two && facts.length" class="pair-facts" data-testid="comparison-facts">
          <span v-for="fact in facts" :key="fact.label">{{ fact.label }}<b :class="{different:fact.value==='不同'}">{{ fact.value }}</b></span>
        </div>
        <div class="quick-wrap" :class="{'many-results':!two}">
          <table class="quick-compare" data-testid="quick-compare"
                 :style="data.count>2 ? {minWidth:(122+148*data.count)+'px'} : undefined"
                 :aria-label="two ? '两次实验的主要结果' : '按所选顺序展示实验结果'">
            <thead>
              <tr>
                <th scope="col">指标</th>
                <th v-for="(run,index) in data.experiments" :key="run.name" scope="col">
                  <button class="open-run" :title="displayRun(run.name)" @click="$emit('open-report',run.name,'',run.attempt || '')">
                    {{ shortName(run.name) }}<span aria-hidden="true"> ↗</span>
                  </button>
                  <small v-if="two">{{ index===0 ? '参考' : '对照' }}</small>
                  <span v-if="columnTitle(run)" class="column-title" :title="columnTitle(run)">{{ columnTitle(run) }}</span>
                </th>
                <th v-if="two" scope="col">变化</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="line in summaryRows" :key="line.key" :data-metric="line.key">
                <th scope="row">{{ line.label }}</th>
                <td v-for="(cell,index) in line.cells" :key="index" :class="cell.tone">
                  <b>{{ cell.text }}</b><small v-if="cell.note">{{ cell.note }}</small>
                </td>
                <td v-if="two" :class="{delta:line.diff!=='—' && line.diff!=='持平'}">{{ line.diff }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="comparedMutation" class="small muted variant-note">变异率按有效变异计算。数量相同也可能测了不同的变异。</p>
        <div v-if="!two || singleSample || verificationNeeded || data.comparison_notes?.length || summaryRows.some(row=>row.diff==='—')" class="scope-line" data-testid="scope-summary">
          <span v-if="singleSample" data-testid="single-sample">每组仅 1 次，无法判断稳定性</span>
          <span v-if="verificationNeeded">模型来源待确认</span>
          <span v-if="data.comparison_notes?.length">实验条件有差异或未确认</span>
          <span v-if="!two">选择两个实验可查看逐条变化</span>
          <span v-else-if="summaryRows.some(row=>row.diff==='—')">— 表示不计算差值</span>
        </div>
        <details v-if="highlights.length || comparedMutation || linked?.report?.repeat" class="compare-section" data-testid="change-detail">
          <summary>用例变化与复测</summary>
          <p v-if="highlights.length" class="pair-counts" data-testid="comparison-highlights"><span v-for="item in highlights" :key="item">{{ item }}</span></p>
          <p v-if="comparedMutation" data-testid="comparison-mutation">{{ comparedMutation }}</p>
          <template v-if="linked?.report?.repeat">
            <p>{{ repeatText(linked.report.repeat) }}</p>
            <p v-for="item in repeated" :key="item.key">{{ item.label }} {{ item.count }} 条
              <code v-for="ex in item.examples.slice(0,3)" :key="ex.id">{{ ex.name }}</code>
            </p>
          </template>
        </details>
      </template>
      <details class="compare-section" :open="showPlatforms" data-testid="comparison-conditions">
        <summary>对比条件与数据来源</summary>
        <div class="muted small">
          版本 {{ data.comparison_sha256?.slice(0, 12) || '未记录' }}
          <span v-if="two"> · CSV 的用例增减在对照行，无法配对时留空。</span>
        </div>
      <div v-if="data.cross_platform_audit && (data.cross_platform_audit.is_cross_platform || data.cross_platform_audit.authenticity_note || data.cross_platform_audit.mixed_real_and_simulated || (data.cross_platform_audit.confounders || []).length)"
        class="alert" :class="data.cross_platform_audit.attribution_verdict === 'mixed_simulation_invalid' ? 'alert-danger' : (data.cross_platform_audit.attribution_verdict === 'controlled_comparable' && !data.cross_platform_audit.authenticity_note ? 'alert-success' : 'alert-warning')"
        style="margin-bottom:12px" data-testid="cross-platform-audit">
        <strong>跨平台对照与一致性核对（{{ (data.cross_platform_audit.platform_labels || []).join(' / ') }}）</strong>
        <div>{{ data.cross_platform_audit.summary }}</div>
        <div v-if="data.cross_platform_audit.authenticity_note">{{ data.cross_platform_audit.authenticity_note }}</div>
        <ul v-if="(data.cross_platform_audit.confounders || []).length" class="plain-list small" style="margin-top:4px">
          <li v-for="(c, i) in data.cross_platform_audit.confounders" :key="i">{{ c }}</li>
        </ul>
      </div>
      <p v-if="singleSample" class="muted small" data-testid="sample-warning">每组只选了一次。判断表现是否稳定，请保持其他条件一致，多次独立生成测试。</p>
      <div v-if="data.comparison_notes?.length" class="alert alert-warning small" data-testid="comparison-notes">
        <strong>请检查所选实验的条件</strong>
        <div v-for="note in data.comparison_notes" :key="note">{{ note }}</div>
      </div>
      </details>
      <details class="compare-section" :open="showPlatforms" data-testid="all-metrics">
        <summary>完整指标与运行配置</summary>
      <div v-if="coverageBars.length" class="coverage-chart" data-testid="coverage-chart">
        <h4>覆盖率对比 <small>按所选顺序 · 0–100%</small></h4>
        <div v-for="row in coverageBars" :key="row.name" class="coverage-row">
          <strong :title="row.name">{{ displayRun(row.name) }}</strong>
          <div v-for="bar in row.bars" :key="bar.label" class="coverage-item">
            <span>{{ bar.label }}</span>
            <span v-if="bar.value !== null" class="bar-track" aria-hidden="true"><i :style="{width:bar.value+'%'}"></i></span>
            <span v-else class="bar-unavailable">未取得有效值</span>
            <b v-if="bar.value !== null" class="num">{{ bar.value.toFixed(1) }}%</b>
          </div>
        </div>
      </div>
      <div class="table-wrap" tabindex="0" aria-label="实验指标明细，可横向滚动">
        <table class="data-table">
          <thead>
            <tr>
              <th>实验</th><th>配置组 / 角色</th><th>状态</th><th>平台 / 硬件 / 真实性</th><th>模型</th><th>执行用例</th><th>通过</th>
              <th>失败</th><th>错误</th><th>跳过</th><th>通过率</th><th>静态断言</th>
              <th>覆盖率</th><th>分支覆盖率</th>
              <th v-for="tool in mutationColumns" :key="tool">变异 {{ tool }}</th>
              <th v-if="!mutationColumns.length">变异率</th>
              <th>变异缺口</th><th>覆盖缺口</th><th>缺陷检出率</th><th>Token</th><th>分口径费用</th><th>耗时</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in data.experiments" :key="row.name">
              <td><strong :title="row.name">{{ runLabel(row) }}</strong>
                <div v-if="row.organization?.number" class="muted small">{{ groupName(row) || '未分组' }}
                  <span v-if="row.organization.source_number"> · 来源 {{ runNumber(row.organization.source_number) }}</span>
                </div>
              </td>
              <td><div class="muted small">{{ row.variant }}</div><span class="pill" :class="roleClass(row.role?.category)">{{ row.role?.label }}</span>
                <div v-if="row.attempt" class="small" :class="row.test_version === 'original' ? 'muted' : 'pill pill-warning'">{{ executedLabel(row) }}</div>
              </td>
              <td><RunStatus :run="row" :label="statusLabel(row.status)" /><div v-if="row.failure_reason" class="muted small">{{ row.failure_reason }}</div></td>
              <td>
                <span class="pill" :class="row.platform_kind === 'cloud' ? 'pill-primary' : (row.platform_kind === 'local' ? 'pill-success' : 'pill-muted')">{{ row.platform_label || row.model_mode }}</span>
                <span v-if="row.simulated_evidence === true" class="pill pill-warning" style="margin-left:4px">模拟</span>
                <span v-else-if="row.simulated_evidence === false" class="muted small"> 记录标明非模拟</span>
                <span v-else class="pill pill-warning" style="margin-left:4px">真实性待核实</span>
                <div class="muted small">{{ row.hardware_summary || '硬件未记录' }}</div>
              </td>
              <td>{{ row.model }}<div class="muted small">{{ row.model_mode }}</div>
                <div class="small" data-testid="temperature-evidence">
                  <strong v-if="row.evidence_warning" role="alert">{{ row.evidence_warning }}</strong>
                  <div v-if="row.model_mode === 'api' || row.request_protocol">请求协议 {{ row.request_protocol ?? '未核实' }}</div>
                  <div v-if="row.model_mode === 'api'">服务地址摘要 {{ row.endpoint_sha256?.slice(0, 12) || '未知' }} · 实际硬件需另行核实</div>
                  配置温度 {{ row.configured_temperature ?? '未核实' }} · 请求温度 {{ row.request_temperature ?? '未核实' }}
                  · 服务端确认温度 {{ row.confirmed_temperature ?? '未核实' }}
                  <strong v-if="row.confirmed_temperature != null && row.request_temperature != null && row.confirmed_temperature !== row.request_temperature">请求与确认不一致</strong>
                  <div>输出上限 · 配置 {{ row.configured_max_tokens ?? '未核实' }} · 请求 {{ row.request_max_tokens ?? '未核实' }} · 服务端确认 {{ row.confirmed_max_tokens ?? '未核实' }}</div>
                </div>
              </td>
              <td class="num">{{ cell(row.use_cases, row.metric_states?.tests) }}
                <div class="muted small">{{ scopeLabel(row) }}</div>
                <div class="muted small">生成文件 {{ generatedCases(row) ?? '未核实' }}<template v-if="generatedCases(row) != null"> · 通过 {{ row.test_count_audit.generated_case_counts.passed }}</template></div>
              </td>
              <td class="num">{{ cell(row.passed, row.metric_states?.tests) }}</td>
              <td class="num">{{ cell(row.test_counts?.failed, row.metric_states?.tests) }}</td>
              <td class="num">{{ cell(row.test_counts?.errors, row.metric_states?.tests) }}</td>
              <td class="num">{{ cell(row.test_counts?.skipped, row.metric_states?.tests) }}</td>
              <td class="num">{{ row.test_counts && row.test_counts.pass_rate !== null && row.test_counts.pass_rate !== undefined ? `${row.test_counts.pass_rate}%${stateSuffix(row.metric_states?.tests)}` : stateLabel(row.metric_states?.tests) }}</td>
              <td class="num">{{ row.static_assertions ?? row.assertions ?? '—' }}
                <div v-if="row.static_test_blocks" class="muted small">{{ row.static_test_blocks }} 个静态测试块 · 每块 {{ row.static_assertions_per_block }}</div>
              </td>
              <td class="num">{{ ratioCell(row.line_covered, row.line_total, row.line_ratio, row.metric_states?.line_coverage) }}<div v-if="row.line_total" class="muted small">{{ unitName(row) }}</div>
                <div v-if="row.line_total" class="muted small">{{ row.coverage_scope === 'focus_files' ? '目标文件' : row.coverage_scope === 'report_totals' ? '原生报告汇总' : '范围待核实' }}</div>
                <div v-if="row.project_statements_added != null" class="muted small">项目新增 {{ row.project_statements_added }} 条语句（共 {{ row.project_statements_total }} 条）</div>
                <div v-else-if="row.project_lines_added != null" class="muted small">项目新增 {{ row.project_lines_added }} 行（共 {{ row.project_lines_total }} 行）</div>
              </td>
              <td class="num">{{ ratioCell(row.branch_covered, row.branch_total, row.branch_ratio, row.metric_states?.branch_coverage) }}
                <div v-if="row.project_branches_added != null" class="muted small">项目新增 {{ row.project_branches_added }} 个分支（共 {{ row.project_branches_total }} 个）</div>
              </td>
              <td v-for="tool in mutationColumns" :key="tool" class="num">
                {{ mutationSkipReason(row) ? '已跳过' : mutationText(row.mutation_tools?.[tool], row.metric_states?.mutation) }}
                <div class="muted small">{{ mutationBasis(row.mutation_tools?.[tool]) || mutationReason(row) }}</div>
              </td>
              <td v-if="!mutationColumns.length" class="num">{{ mutationSkipReason(row) ? '已跳过' : stateLabel(row.metric_states?.mutation) }}
                <div class="muted small">{{ mutationReason(row) }}</div>
              </td>
              <td class="num">{{ comparedMutationGaps(row) }}</td>
              <td class="num">{{ row.coverage_gaps ?? '未测得' }}</td>
              <td class="num">{{ row.defect_rate === null || row.defect_rate === undefined ? stateLabel(row.metric_states?.defect_injection) : `${row.defect_rate}%` }}</td>
              <td class="num">{{ row.token_total ?? '未记录' }}</td>
              <td class="small" data-testid="cost-summary">{{ row.cost_summary?.display || '费用未知' }}</td>
              <td class="num">{{ row.wall_seconds !== null && row.wall_seconds !== undefined ? `${Number(row.wall_seconds).toFixed(1)}s` : '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      </details>
      <details v-if="(data.groups || []).length" class="compare-section">
        <summary>分组统计</summary>
        <p class="muted small">这里只描述所选实验。每项的 n 是有该指标的记录数，独立生成样本数可能更少。正式对照请另做聚合核对。</p>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>组</th><th>实验数</th><th>用例数 mean / median</th><th>覆盖率（均值 / 中位数）</th><th>断言 mean</th><th>变异 mean</th><th>缺陷检出 mean</th><th>Token mean</th></tr></thead>
            <tbody>
              <tr v-for="g in data.groups" :key="g.group">
                <td><strong>{{ g.group }}</strong><div class="muted small">{{ (g.experiments || []).map(displayRun).join('、') }}</div>
                  <div v-for="note in g.comparison_notes" :key="note" class="small" data-testid="group-note">{{ note }}</div>
                </td>
                <td class="num">{{ g.count }}</td>
                <td class="num">{{ statText(g.use_cases) }}
                  <div class="muted small">生成文件 {{ statText(g.generated_test_total) }}</div>
                  <div class="muted small">生成通过 {{ statText(g.generated_test_passed) }}</div>
                </td>
                <td class="num" data-testid="group-line-coverage">
                  <template v-if="g.line_ratio?.n">
                    {{ unitName(g) }} {{ g.line_ratio.mean }}% / {{ g.line_ratio.median }}% (n={{ g.line_ratio.n }})
                    <div class="muted small">最小 / 最大 {{ g.line_ratio.min }}% / {{ g.line_ratio.max }}%</div>
                  </template>
                  <template v-else-if="g.coverage_unit === 'mixed'">口径不同，不合并</template>
                  <template v-else>未测得 (n=0)</template>
                </td>
                <td class="num">{{ statText(g.assertions) }}</td>
                <td>
                  <template v-if="Object.keys(g.mutation || {}).length">
                    <div v-for="(s, tool) in g.mutation" :key="tool" class="small">
                      {{ tool }} · {{ statText(s) }}
                      <div class="muted">{{ mutationSample(s) }}</div>
                    </div>
                  </template>
                  <span v-else class="muted">未测得</span>
                </td>
                <td class="num">{{ statText(g.defect_rate) }}</td>
                <td class="num">{{ statText(g.token_total) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </details>
      <details v-if="data.pairwise?.console || data.pairwise?.markdown" class="compare-section">
        <summary>原始对比报告</summary>
        <pre v-if="data.pairwise.console" class="code-viewer" style="max-height:360px">{{ data.pairwise.console }}</pre>
        <div v-if="data.pairwise.markdown" class="markdown-body" v-html="renderMarkdown(data.pairwise.markdown)"></div>
      </details>
    </div>

    <div v-if="error" class="alert alert-danger">{{ error }}</div>
  </div>
</template>

<script setup>
import { comparisonOrder, executedLabel, groupName, groupNames, matchesRun, runLabel, runNumber, runTitle } from '../utils/experimentLabels'
function unitName(row) {
  return ({statement: '语句覆盖率', line: '行覆盖率', mixed: '覆盖率（混合口径）'})[row?.coverage_unit] || '覆盖率'
}
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api } from '../api'
import { mutationBasis, mutationSample, mutationPair, mutationReason, mutationSkipReason, comparedMutationGaps, resultTable } from '../utils/mutation'
import { generatedCases, scopeLabel } from '../utils/caseCounts'
import { renderMarkdown } from '../markdown'
import RoundReview from './RoundReview.vue'
import RunStatus from './RunStatus.vue'
import { sourceIsOnRight, matchesReport, comparisonHighlights, transitions, repeatText } from '../utils/roundReview'

const props = defineProps({
  runsDir: { type: String, default: '' },
  experiments: { type: Array, default: () => [] },
  initialSelection: { type: Array, default: () => [] },
  linkedReport: Object,
})
const emit = defineEmits(['toast', 'refresh', 'open-report'])

const search = ref('')
const groups = computed(() => groupNames(props.experiments))
const groupFilter = ref(null)
const displayRun = name => runLabel(props.experiments.find(e => e.name === name)) || name
const shortName = name => runNumber(props.experiments.find(e => e.name === name)?.organization?.number) || displayRun(name)
function columnTitle(run) {
  const exp=props.experiments.find(e=>e.name===run.name)
  if (!exp?.organization?.number) return ''
  const title=runTitle(exp)
  return title!==run.name ? title : run.variant || ''
}
const linked = ref(null)
const historyOnly = ref(false)
function pairName(index) {
  const name=shortName(linked.value.names[index])
  const n=/^run-(\d+)-/.exec(linked.value.attempts[index])
  return (historyOnly.value || linked.value.sameExperiment) && n ? name+' 第 '+Number(n[1])+' 次运行' : name
}
const selected = ref([])
const reversedOrigin = computed(() => sourceIsOnRight(selected.value, props.experiments))
const data = ref(null)
const highlights = computed(() => comparisonHighlights(historyOnly.value ? linked.value?.report : data.value?.pairwise?.round_review))
const facts = computed(() => {
  const r=data.value?.pairwise?.round_review
  if (!r?.reference_attempt || ['unknown','incomparable','unverified_generation'].includes(r.verdict)) return []
  const rows=[['same_generated_pair','生成的测试代码'],['same_tests','运行的测试代码'],['same_cases','逐条结果']].map(([k,label]) =>
    ({label,value:r[k]===true?'相同':r[k]===false?'不同':'无法确认'}))
  const temp=r.parameters?.find(p=>p.key==='temperature')?.configured
  if (Array.isArray(temp) && temp.length===2 && temp.every(Number.isFinite) && temp[0]!==temp[1]) {
    rows.unshift({label:'配置温度',value:temp.join(' → ')})
  }
  return rows
})
const two = computed(() => data.value?.experiments?.length===2)
const showPlatforms = computed(() => !two.value && !!data.value?.cross_platform_audit?.is_cross_platform)
const summaryRows = computed(() => resultTable(data.value?.experiments, data.value?.pairwise?.round_review,stateLabel))
const singleSample = computed(() => data.value?.experiments?.length>=2 && data.value.groups?.length &&
  data.value.groups.every(g=>Number(g.count || 0)<=1))
const verificationNeeded = computed(() => !!data.value?.cross_platform_audit?.authenticity_note)
const repeated = computed(() => transitions(linked.value?.report?.repeat?.case_delta).filter(row=>!['still_passed','previously_skipped'].includes(row.key)))
const comparedMutation = computed(() => mutationPair(data.value?.pairwise?.round_review,data.value?.experiments))
function chooseOther() {
  const same = linked.value?.sameExperiment
  invalidateComparison()
  linked.value = null
  historyOnly.value = false
  selected.value = same ? [] : selected.value.filter(name=>props.experiments.some(row=>row.name===name))
}
const comparedNames = computed(() => data.value?.experiments.map(row => row.name) || [])
const loading = ref(false)
const importing = ref(false)
const error = ref('')
let requestId = 0

async function onImportCloud(event) {
  const file = event.target.files?.[0]
  if (!file || !props.runsDir) return
  importing.value = true
  error.value = ''
  try {
    const text = await file.text()
    const res = await api.importCloudRun({ runs_dir: props.runsDir, record: text })
    const count = (res.imported || []).length
    const dup = (res.skipped_duplicates || []).length
    emit('toast', { type: 'success', msg: `已导入 ${count} 条云端实验记录` + (dup ? `（跳过重复 ${dup} 条）` : '') })
    emit('refresh')
  } catch (e) {
    error.value = e.message
    emit('toast', { type: 'error', msg: e.message })
  } finally {
    importing.value = false
    event.target.value = ''
  }
}

const filteredExperiments = computed(() => {
  const q = search.value.trim().toLowerCase()
  return props.experiments.filter(e => (groupFilter.value === null || groupName(e) === groupFilter.value) && matchesRun(e, q))
})
const metricIssues = computed(() => {
  const issues = []
  for (const row of data.value?.experiments || []) {
    if (row.status === 'generated' && !row.attempt && row.execution_summary_read?.status === 'missing') continue
    const tests = row.metric_details?.tests || {}
    const state = row.metric_states?.tests
    const reason = tests.reason || row.execution_summary_read?.reason || ''
    if (reason && !['measured', 'zero'].includes(state)) {
      issues.push({ name: runLabel(row), reason })
    }
  }
  return issues
})
const coverageBars = computed(() => {
  const rows = data.value?.experiments || []
  if (rows.length > 8) return []
  const entries = rows.map(row => ({
    name: row.name,
    bars: ['line','branch'].map(key => {
      const covered = row[key + '_covered']
      const total = row[key + '_total']
      const state = row.metric_states?.[key + '_coverage']
      const measured = ['measured', 'zero'].includes(state) && Number.isInteger(total) && total > 0 &&
        Number.isInteger(covered) && covered >= 0 && covered <= total
      const label = key === 'branch' ? '分支' : ({ statement: '语句', line: '行', mixed: '混合' })[row.coverage_unit]
      return { label: label || '未知', value: measured && label && label !== '混合' ? 100 * covered / total : null }
    })
  }))
  return entries.some(row => row.bars.some(bar => bar.value !== null)) ? entries : []
})
const mutationColumns = computed(() => {
  const tools = new Set()
  for (const row of data.value?.experiments || []) {
    for (const tool of Object.keys(row.mutation_tools || {})) tools.add(tool)
  }
  return Array.from(tools)
})

async function downloadComparison(format) {
  const shown = data.value
  if (!shown) return
  error.value = ''
  try {
    if (!/^[a-f0-9]{64}$/.test(shown.comparison_sha256 || '')) {
      throw new Error('当前结果缺少可核对的版本信息，请刷新后重新对比。')
    }
    const blob = await api.exportComparison(shown.runs_dir, comparedNames.value, format, shown.comparison_sha256)
    if (data.value !== shown) return
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    try {
      link.href = url
      link.download = 'comparison.' + format
      document.body.appendChild(link)
      link.click()
    } finally {
      link.remove()
      setTimeout(() => URL.revokeObjectURL(url), 30000)
    }
  } catch (e) {
    if (data.value !== shown) return
    if (e.status === 409) {
      invalidateComparison()
      if (linked.value) historyOnly.value = true
    }
    error.value = e.message
    emit('toast', { type: 'error', msg: e.message })
  }
}

// A selection can change and change back before the first response arrives.
function invalidateComparison() {
  requestId++
  data.value = null
  loading.value = false
  error.value = ''
}
watch(selected, invalidateComparison, { flush: 'sync' })
onBeforeUnmount(invalidateComparison)
watch(() => props.runsDir, () => {
  linked.value = null
  historyOnly.value = false
  groupFilter.value = null
  selected.value = []
  search.value = ''
})
watch(() => props.initialSelection, names => {
  const link=props.linkedReport
  linked.value = link?.directory === props.runsDir ? link : null
  historyOnly.value = !!linked.value?.sameExperiment
  selected.value = linked.value ? (historyOnly.value ? [] : [...linked.value.names]) : link ? [] : [...names]
  // A single report provides the first selection. Wait for the second one or an explicit single export.
  if (selected.value.length >= 2) load()
}, { immediate: true })
watch(() => props.experiments, experiments => {
  if (linked.value) return
  const available = new Set(experiments.map(item => item.name))
  const remaining = selected.value.filter(name => available.has(name))
  if (remaining.length !== selected.value.length) selected.value = remaining
})

function roleClass(c) {
  return ({ baseline: 'pill-primary', revision: 'pill-success', comparison: 'pill-warning', sample: 'pill-muted' }[c] || '')
}
function statusLabel(s) {
  return ({ finished: '已完成', failed: '失败', cancelled: '已取消', timed_out: '执行超时', interrupted: '已中断', generated: '已生成草稿', created: '已创建' }[s] || s || '未知')
}
function stateLabel(s) {
  return ({
    measured: '已测得', zero: '结果为零', not_measured: '未测得', not_executed: '未执行',
    execution_failed: '执行失败', not_applicable: '不适用', disabled: '已关闭',
    cancelled: '已取消', interrupted: '已中断',
    partial: '部分测得', inconsistent: '口径不一致', parse_error: '解析失败',
    stale: '缓存过期/重算异常', unknown: '状态未知',
  }[s] || (s ? s : '未测得'))
}
function stateSuffix(state) {
  return state && !['measured', 'zero'].includes(state) ? `（${stateLabel(state)}）` : ''
}
function cell(v, state) {
  if (v !== null && v !== undefined) return `${v}${stateSuffix(state)}`
  return stateLabel(state)
}
function metricText(v, state) {
  if (v !== null && v !== undefined) return `${v}${stateSuffix(state)}`
  return stateLabel(state)
}
function ratioValue(v) {
  if (v === null || v === undefined || v === '') return null
  if (typeof v === 'number') return Number.isFinite(v) ? v : null
  const n = Number(v)
  if (Number.isFinite(n)) return n
  // 模板口径字符串形如 "75.0%（3/4）"；提取前导百分比数值，绝不默认 0。
  const match = String(v).match(/[-+]?\d+(?:\.\d+)?/)
  if (!match) return null
  const parsed = Number(match[0])
  return Number.isFinite(parsed) ? parsed : null
}
function lineCoverText(m, state) {
  if (!m || !m.line_total) return state && !['measured', 'zero'].includes(state) ? stateLabel(state) : '未测得'
  const ratio = ratioValue(m.line_ratio)
  return `${ratio === null ? '—' : ratio.toFixed(1)}%${stateSuffix(state)}`
}
function ratioCell(covered, total, ratio, state) {
  if (!total) return stateLabel(state)
  const n = ratioValue(ratio)
  return `${covered}/${total} (${n === null ? '—' : n.toFixed(1)}%)${stateSuffix(state)}`
}
function mutationText(info, state) {
  if (!info) return stateLabel(state || 'not_measured')
  const rate = ratioValue(info.effective_rate)
  if (rate === null) return stateLabel(state === 'measured' || state === 'zero' ? 'not_measured' : (state || 'not_measured'))
  return `${rate.toFixed(1)}%${stateSuffix(state)}`
}
function statText(s) {
  if (!s || !s.n) return '—'
  return `${Number(s.mean).toFixed(2)} / ${Number(s.median).toFixed(2)} (n=${s.n})`
}

async function load() {
  const directory = props.runsDir
  const names = [...selected.value]
  if (!directory || !names.length) return
  const id = ++requestId
  data.value = null
  loading.value = true
  error.value = ''
  try {
    const result = await api.compare(directory, names)
    if (id !== requestId) return
    const rows = result?.experiments
    if (result?.runs_dir !== directory || !Array.isArray(rows) || rows.length !== names.length ||
        result.count !== names.length || rows.some((row, index) => row?.name !== names[index])) {
      throw new Error('对比结果与当前实验空间或选择不符，请刷新数据后重新对比。')
    }
    if (linked.value && !matchesReport(linked.value,result)) {
      historyOnly.value = true
      return
    }
    data.value = result
  } catch (e) {
    if (id !== requestId) return
    if (linked.value) {
      historyOnly.value = true
      return
    }
    error.value = e.message
    emit('toast', { type: 'error', msg: e.message })
  } finally {
    if (id === requestId) loading.value = false
  }
}
</script>

<style scoped>
.comparison-result { position:relative; min-width:0; }
.result-heading { gap:10px; flex-wrap:wrap; }
.export-menu { position:relative; }
.export-menu summary { cursor:pointer; list-style:none; }
.export-menu summary::after { content:'⌄'; font-size:15px; }
.export-menu summary::-webkit-details-marker {display:none;}
.export-menu>div { position:absolute; display:grid; gap:6px; z-index:12; width:225px; right:0; top:calc(100% + 5px); background:white;
  box-shadow:0 8px 26px #20345b1f; border:1px solid var(--border); border-radius:12px; padding:12px; }
.export-menu small { color:var(--text-muted); line-height:1.6; }
.pair-alert { margin:10px 0; border-left:3px solid #d58920; padding:8px 12px; color:#8a3c0d; background:#fff9ef; }
.quick-wrap { border:1px solid var(--border); border-radius:12px; overflow:hidden; margin-top:12px; }
.quick-compare { width:100%; table-layout:fixed; border-collapse:collapse; font-size:14px; text-align:left; font-variant-numeric:tabular-nums; }
.quick-compare :is(th,td) { padding:11px 18px; text-align:left; vertical-align:middle; overflow-wrap:anywhere; }
.quick-compare thead th { background:#f3f6fc; font-weight:600; color:var(--text-secondary); }
.quick-compare thead th:first-child { width:19%; }
.quick-compare thead th:last-child { width:19%; }
.quick-compare tbody :is(th,td) { border-top:1px solid #e7ecf4; }
.quick-compare tbody th { font-weight:500; color:#435572; }
.quick-compare .column-title {display:block; color:#475b77; font-size:13px; font-weight:500; margin-top:4px; max-width:100%; text-overflow:ellipsis; white-space:nowrap; overflow:hidden;}
.quick-compare tr:hover td,.quick-compare tr:hover th[scope=row] { background:#f8faff; }
.quick-compare td b { font-size:16px; font-weight:620; line-height:1.35; }
.quick-wrap:not(.many-results) .quick-compare td:last-child { font-size:13px; color:#64728a; }
.quick-wrap.many-results { overflow-x:auto; }
.many-results .quick-compare thead th:first-child {width:122px;}
.many-results .quick-compare thead th:last-child {width:auto;}
.many-results .quick-compare :is(th,td){padding:10px 12px}
.many-results .quick-compare td small{display:block;margin:3px 0 0;line-height:1.5;text-wrap:balance}
.many-results .open-run{max-width:100%;overflow-wrap:anywhere}
.quick-compare td.delta { color:#243f7f; font-weight:650; }
.quick-compare td.attention { color:#994515; }
.quick-compare small { display:inline-block; margin-left:10px; font-size:12px; font-weight:400; color:var(--text-muted); }
.quick-compare td.attention small {color:inherit;}
.open-run { background:none; border:none; padding:0; margin:0; cursor:pointer; color:var(--primary); font-size:15px; font-weight:650; text-align:left; }
.open-run:hover { text-decoration:underline; }
.scope-line { display:flex; flex-wrap:wrap; gap:5px 24px; margin:14px 0 18px; font-size:13px; color:#69512d; }
.scope-line span:last-child { color:var(--text-muted); }
.scope-line span:first-child {color:#82511c;}
.variant-note { margin:8px 0 0; }
.compare-section { border-top:1px solid #e3e9f3; }
.compare-section>summary { cursor:pointer; padding:13px 1px; font-size:14px; font-weight:550; }
.compare-section>summary:hover,.compare-section[open]>summary { color:var(--primary); }
.compare-section[open] { padding-bottom:15px; }
.compare-section .alert { margin:10px 0; }
@media(max-width:1120px) {
  .quick-compare :is(th,td) {padding:10px 12px;}
  .quick-compare small {margin-left:6px;}
}
.pair-navigation .card-header { gap:12px; flex-wrap:wrap; margin:0; }
.pair-title,.pair-counts,.pair-mutation { display:flex; gap:8px 18px; flex-wrap:wrap; align-items:center; min-width:0; overflow-wrap:anywhere; }
.pair-navigation p,.pair-navigation .review-panel { margin-top:12px; }
.pair-title strong { font-size:16px; }
.pair-changes { margin:14px 0; overflow-wrap:anywhere; }
.pair-counts,.pair-mutation { margin:8px 0; font-size:14px; font-variant-numeric:tabular-nums; }
.pair-facts { display:flex; gap:6px 22px; flex-wrap:wrap; color:var(--text-secondary,#465b79); font-size:13px; }
.pair-facts b { color:#2c5279; margin-left:7px; font-weight:600; }
.pair-facts b.different { color:#274dab; background:#eef3ff; padding:2px 6px; border-radius:5px; }
.pair-counts span { border-radius:6px; padding:5px 9px; background:var(--surface-subtle,#f5f7fc); }
.pair-mutation { padding:6px 0; }
.comparison-direction {
  flex-wrap: wrap;
  margin: 12px 0;
  background: var(--surface-subtle);
  padding: 10px 12px;
  border-radius: 8px;
  overflow-wrap: anywhere;
  font-size: 13px;
}
.comparison-direction > div { min-width: 0; }
.direction-notice { margin-top: 4px; color: #92400e; }
</style>
