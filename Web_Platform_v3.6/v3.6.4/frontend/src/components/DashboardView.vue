<template>
  <div class="workspace">
    <section aria-labelledby="practice-heading">
      <div class="workspace-heading">
        <h1 id="practice-heading">测试工作台</h1>
        <details class="workspace-path">
          <summary><UiIcon name="folder" />空间路径</summary>
          <code>{{ runsDir || '尚未选择实验空间' }}</code>
        </details>
      </div>
      <div class="practice-grid">
        <button v-for="(item, i) in practices" :key="item.target" type="button"
                class="practice" :data-testid="'practice-'+(i+1)"
                :aria-label="item.action+' · '+item.title" @click="$emit('navigate',item.target)">
          <PracticeArt :step="i+1" />
          <span class="practice-index">实践 {{ i+1 }}</span>
          <strong>{{ item.title }}</strong>
          <span class="practice-note">{{ item.note }}</span>
          <span class="practice-link">{{ item.link }} <UiIcon name="arrow" /></span>
        </button>
      </div>
    </section>

    <section class="workspace-metrics" :aria-busy="loading">
      <div class="workspace-heading">
        <h2>实验概览</h2>
        <span v-if="loading" role="status" class="muted">正在加载实验数据…</span>
        <span v-else-if="!error" class="muted small">当前空间 · 仅统计已测数据</span>
      </div>
      <div v-if="error" class="alert alert-danger" role="alert">
        {{ error }} <button class="btn btn-sm" @click="load">重试</button>
      </div>
      <div v-else-if="!runsDir" class="empty">还没有实验空间。新建实践 1 后将按项目建立空间。</div>
      <div class="grid-4 metric-grid">
        <div class="kpi-card metric-0">
          <UiIcon class="metric-icon" name="experiment" />
          <div class="kpi-label">实验总数</div>
          <div class="kpi-value num">{{ data.counts?.experiments ?? '—' }}</div>
          <div class="kpi-sub">已完成 {{ data.counts?.finished ?? '—' }} · 异常 {{ data.counts?.failed ?? '—' }}</div>
        </div>
        <div class="kpi-card metric-1">
          <UiIcon class="metric-icon" name="coverage" />
          <div class="kpi-label">{{ data.averages?.coverage_unit === 'statement' ? '平均语句覆盖率' : data.averages?.coverage_unit === 'line' ? '平均行覆盖率' : '平均覆盖率' }}</div>
          <div class="kpi-value num">{{ pct(linePercent) }}</div>
          <div class="kpi-sub">{{ data.averages?.coverage_unit === 'mixed' ? '口径不同，不合并' : '已完成且测得覆盖率的实验' }}</div>
        </div>
        <div class="kpi-card metric-2">
          <UiIcon class="metric-icon" name="checklist" />
          <div class="kpi-label">平均用例数</div>
          <div class="kpi-value num">{{ fmt(data.averages?.use_cases) }}</div>
          <div class="kpi-sub">平均缺陷检出率 {{ pct(data.averages?.defect_rate) }}</div>
        </div>
        <div class="kpi-card metric-3">
          <UiIcon class="metric-icon" name="tokens" />
          <div class="kpi-label">当前空间累计 Token</div>
          <div class="kpi-value num">{{ fmtInt(data.averages?.total_tokens) }}</div>
          <div class="kpi-sub">全部空间任务 · 活动 {{ data.counts?.active_jobs ?? '—' }} · 成功 {{ data.counts?.succeeded_jobs ?? '—' }}</div>
        </div>
      </div>
      <div v-if="mutationTools.length" class="kv-grid" style="margin-top:14px">
        <div v-for="t in mutationTools" :key="t.tool" class="kv-item">
          <span class="muted">{{ t.tool }} 平均有效杀死率</span>
          <strong class="num">{{ pct(t.rate) }}</strong>
          <span class="small">{{ mutationSample(data.averages.mutation_samples?.[t.tool]) }}</span>
        </div>
      </div>
    </section>

    <div class="grid-2 workspace-focus">
      <EnvironmentHealth :refresh-key="refreshKey" @navigate="$emit('navigate', $event)" />
      <div class="card">
        <div class="card-header">
          <h3 class="card-title"><UiIcon name="clock" />最近实验</h3>
          <button class="btn btn-sm" @click="$emit('navigate', 'experiments')">查看全部</button>
        </div>
        <div v-if="!(data.recent_experiments || []).length" class="empty recent-empty">
          <UiIcon name="folder" />
          <span>{{ loading ? '正在加载…' : error ? '未能读取实验' : '还没有实验。选择“基线测试生成”开始。' }}</span>
        </div>
        <div v-for="e in data.recent_experiments || []" :key="e.name" class="list-row clickable" role="button" tabindex="0" @keydown.enter.prevent="$event.currentTarget.click()" @keydown.space.prevent="$event.currentTarget.click()" @click="$emit('open-experiment', e.name, runsDir)">
          <div style="min-width:0">
            <div class="list-title">{{ e.variant || e.name }}</div>
            <div class="muted small">{{ e.model || '未记录模型' }} · {{ e.framework || '框架未识别' }} · {{ e.created_at || '' }}</div>
          </div>
          <div class="list-right">
            <span class="pill" :class="roleClass(e.role_category)">{{ e.role_label }}</span>
            <span class="pill" :class="statusClass(e.status)">{{ e.status_label || statusLabel(e.status) }}</span>
          </div>
        </div>
      </div>

    </div>
    <div class="grid-2 workspace-activity">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">失败与可恢复实验</h3>
          <span class="muted small">失败也会保留原始回复与阶段记录</span>
        </div>
        <div v-if="!(data.failures || []).length" class="empty">{{ error || loading ? '数据待确认' : '当前没有失败或中断的实验。' }}</div>
        <div v-for="f in data.failures || []" :key="f.name" class="list-row clickable" role="button" tabindex="0" @keydown.enter.prevent="$event.currentTarget.click()" @keydown.space.prevent="$event.currentTarget.click()" @click="$emit('open-experiment', f.name, runsDir)">
          <div style="min-width:0">
            <div class="list-title">{{ f.variant || f.name }} <span class="pill pill-danger">{{ f.status_label || f.status }}</span></div>
            <div class="muted small">{{ f.failure_stage || '—' }}：{{ f.failure_reason || '无详细原因' }}</div>
          </div>
          <div class="list-right">
            <span v-if="f.recoverable" class="pill pill-warning">可恢复/可重试</span>
          </div>
        </div>
      </div>
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">运行中的任务 · 全部空间</h3>
          <button class="btn btn-sm" @click="$emit('navigate', 'jobs')">任务日志</button>
        </div>
        <div v-if="!(data.active_jobs || []).length" class="empty">{{ error || loading ? '数据待确认' : '当前没有排队或运行中的任务。' }}</div>
        <div v-for="j in data.active_jobs || []" :key="j.id" class="list-row clickable" role="button" tabindex="0" @keydown.enter.prevent="$event.currentTarget.click()" @keydown.space.prevent="$event.currentTarget.click()" @click="$emit('open-job', j)">
          <div style="min-width:0">
            <div class="list-title">{{ j.title }}</div>
            <div class="muted small">{{ statusLabel(j.status) }} · {{ j.stage || '' }}</div>
          </div>
          <span class="pill pill-primary">{{ j.status }}</span>
        </div>
      </div>

    </div>
    <div class="workspace-tools">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">本地工具链与语言能力</h3>
          <span class="muted small">按语言和工具分别验证</span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>语言</th><th>构建</th><th>覆盖率工具</th><th>变异工具</th><th>验证状态</th></tr></thead>
            <tbody>
              <tr v-for="row in capabilityRows" :key="row.id">
                <td><strong>{{ row.name }}</strong></td>
                <td>{{ (row.build_tools || []).join(' / ') }}</td>
                <td>{{ (row.coverage_tools || []).join(' / ') }}</td>
                <td>{{ (row.mutation_tools || []).join(' / ') }}</td>
                <td>
                  <span class="pill" :class="row.verified === 'integration' ? 'pill-success' : 'pill-warning'">
                    {{ verifiedLabel(row.verified) }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="tool-status">
          <span v-for="(ok, name) in data.toolchain?.available || {}" :key="name"
            class="pill" :class="ok ? 'pill-success' : 'pill-muted'">
            {{ name }} {{ ok ? '✓' : '未安装' }}
          </span>
        </div>
        <div v-if="data.toolchain?.versions" class="muted small" style="margin-top:8px">
          <span v-for="(v, k) in visibleVersions" :key="k" style="margin-right:12px">{{ k }}: {{ v }}</span>
        </div>
      </div>
    </div>

    <div class="grid-2" style="margin-top:18px">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">最近任务记录 · 全部空间</h3>
          <button class="btn btn-sm" @click="$emit('navigate', 'jobs')">全部任务日志</button>
        </div>
        <div v-if="!recentJobs.length" class="empty">{{ error || loading ? '数据待确认' : '还没有任务记录。' }}</div>
        <div v-for="j in recentJobs" :key="j.id" class="list-row clickable" role="button" tabindex="0" @keydown.enter.prevent="$event.currentTarget.click()" @keydown.space.prevent="$event.currentTarget.click()" @click="$emit('open-job', j)">
          <div style="min-width:0">
            <div class="list-title">{{ j.title }}</div>
            <div class="muted small">{{ statusLabel(j.status) }} · {{ j.stage || '—' }} · {{ j.created_at || '' }}</div>
          </div>
          <span class="pill" :class="statusClass(j.status)">{{ statusLabel(j.status) }}</span>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">常用入口与常见问题</h3>
          <span class="muted small">按需进入，不强制安装无关工具链</span>
        </div>
        <div class="quick-entry-grid">
          <button class="quick-entry" @click="$emit('navigate', 'new-p1')">
            <strong>新建基线实验</strong><span class="muted small">扫描项目、预检并生成测试</span>
          </button>
          <button class="quick-entry" @click="$emit('navigate', 'revision')">
            <strong>改进测试</strong><span class="muted small">修正失败的测试，补测遗漏场景</span>
          </button>
          <button class="quick-entry" @click="$emit('navigate', 'models')">
            <strong>模型配置管理</strong><span class="muted small">管理本地和外部模型，检查连通性</span>
          </button>
          <button class="quick-entry" @click="$emit('navigate', 'experiments')">
            <strong>实验与报告</strong><span class="muted small">筛选、查看详情与导出</span>
          </button>
        </div>
        <details class="advanced" style="margin-top:10px">
          <summary>常见问题（工具缺失 / 模型失败 / 预算与取消）</summary>
          <ul class="guide-list">
            <li class="small">页面显示“未测得 / 未执行 / 不适用”而不是 0：说明对应覆盖率或变异工具未安装、未启用或解析失败，系统不会伪造指标。</li>
            <li class="small">模型 400/422 参数不兼容：后端会按错误逐项省略 stream_options、temperature 或退回非流式，并在模型调用记录中保留调整说明。</li>
            <li class="small">任务取消或超时：会终止测试/覆盖率/变异子进程树；服务重启后未完成任务会标记为已中断，可从实验目录离线恢复解析。</li>
            <li class="small">提示词超出预算：预检会直接阻止而不是静默截断，请缩小 focus_files 或上下文深度。</li>
          </ul>
        </details>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { api } from '../api'
import { mutationSample } from '../utils/mutation'
import UiIcon from './UiIcon.vue'
import PracticeArt from './PracticeArt.vue'
import EnvironmentHealth from './EnvironmentHealth.vue'

const props = defineProps({ env: { type: Object, default: () => ({}) }, runsDir: { type: String, default: '' }, refreshKey: { type: Number, default: 0 } })
defineEmits(['navigate', 'open-job', 'open-experiment', 'toast'])

const data = ref({})
const recentJobs = ref([])
const error = ref('')
const practices = [
  { title: '基线测试生成', note: '从源码生成测试并评估质量', target: 'new-p1', action: '新建实践 1', link: '新建实验' },
  { title: '改进测试', note: '修正失败的测试，补测遗漏场景', target: 'revision', action: '进入实践 2', link: '选择基线' },
  { title: '多参数优化', note: '组合调整参数，对比测试效果', target: 'new-p3', action: '新建实践 3', link: '开始优化' },
]
const linePercent = computed(() => {
  const ratio = data.value.averages?.line_ratio
  return Number.isFinite(ratio) ? ratio * 100 : null
})
const loading = ref(false)
let requestId = 0
async function load() {
  const id = ++requestId
  const directory = props.runsDir
  data.value = {}
  recentJobs.value = []
  error.value = ''
  loading.value = !!directory
  if (!directory) return
  try {
    const dashboard = await api.getDashboard(directory)
    if (id !== requestId || directory !== props.runsDir) return
    if (dashboard.runs_dir !== directory) throw new Error('实验概览与当前空间不符，请重新加载。')
    data.value = dashboard
    recentJobs.value = (dashboard.recent_jobs || []).slice(0, 6)
  } catch (e) {
    if (id === requestId) error.value = e.message
  } finally {
    if (id === requestId) loading.value = false
  }
}

const mutationTools = computed(() => Object.entries(data.value.averages?.mutation_by_tool || {})
  .map(([tool, rate]) => ({ tool, rate })))
const capabilityRows = computed(() => data.value.toolchain?.capability_matrix?.languages ||
  props.env?.capability_matrix?.languages || [])
const visibleVersions = computed(() => {
  const v = data.value.toolchain?.versions || {}
  return Object.fromEntries(Object.entries(v).slice(0, 8))
})

function fmt(v) { return v === null || v === undefined ? '—' : Number(v).toFixed(2).replace(/\.00$/, '') }
function fmtInt(v) { return v === null || v === undefined ? '—' : Number(v).toLocaleString() }
function pct(v) { return v === null || v === undefined || v === '' ? '—' : `${Number(v).toFixed(1)}%` }
function statusLabel(s) {
  return ({ queued: '排队中', running: '运行中', cancelling: '取消请求中', cancelled: '已取消', succeeded: '已完成', failed: '失败', timed_out: '执行超时', interrupted: '已中断', finished: '已完成', generated: '已生成草稿', planning: '规划中', scoring: '评分中' }[s] || s || '未知')
}
function statusClass(s) {
  if (['finished', 'succeeded'].includes(s)) return 'pill-success'
  if (['failed', 'interrupted', 'timed_out'].includes(s)) return 'pill-danger'
  if (['cancelled'].includes(s)) return 'pill-warning'
  if (['running', 'cancelling', 'planning', 'scoring'].includes(s)) return 'pill-primary'
  return ''
}
function roleClass(c) {
  return ({ baseline: 'pill-primary', revision: 'pill-success', comparison: 'pill-warning', sample: 'pill-muted' }[c] || '')
}
function verifiedLabel(v) {
  return ({ integration: '真实集成已验证', synthetic: '合成报告已验证', limited: '部分验证' }[v] || v || '未验证')
}

onMounted(load)
watch(() => [props.runsDir, props.refreshKey], load)
</script>
