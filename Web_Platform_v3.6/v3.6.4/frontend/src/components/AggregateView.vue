<template>
  <div class="aggregation-page">
    <div class="card">
      <div class="card-header">
        <h3 class="card-title">汇总当前空间</h3>
        <div class="btn-row">
          <select class="select" aria-label="选择基准配置组" v-model="baselineVariant" style="width:230px">
            <option value="">基准配置组：自动/默认</option>
            <option v-for="v in variants" :key="v" :value="v">{{ v }}</option>
          </select>
          <button class="btn" :disabled="!runsDir || submitting" @click="load">刷新结果</button>
          <button class="btn btn-primary" :disabled="!canRun" @click="run">运行聚合任务</button>
        </div>
      </div>
      <div class="aggregate-counts" data-testid="aggregate-counts">
        <div><span>实验记录</span><strong>{{ experiments.length }}</strong></div>
        <div><span>有运行记录</span><strong>{{ experiments.filter(e=>e.attempt).length }}</strong></div>
        <div><span>配置组标签</span><strong>{{ variants.length }}</strong></div>
        <div><span>基准配置组</span><strong :title="baselineVariant">{{ baselineVariant || '自动选择' }}</strong></div>
      </div>
      <p class="muted small">上方按当前实验列表计数，整个空间的统计样本数以聚合结果为准。切换空间会重置基准组。</p>
      <p v-if="!loading && !submitting && !hasAttempts && !warning" class="muted small" role="status">当前空间暂无执行记录。请先执行一次测试，再点击“刷新结果”，或切换到有执行记录的空间。</p>
      <div class="btn-row" style="margin-top:10px">
        <a v-if="report.results_csv_exists" class="btn btn-sm"
          :href="api.downloadCsvUrl(report.runs_dir, report.aggregation_id)" target="_blank" rel="noopener">下载 results.csv</a>
        <span v-if="submitting || loading" class="pill" role="status">{{ submitting ? '正在提交聚合任务…' : '正在读取聚合结果…' }}</span>
        <span v-else-if="warning" class="alert alert-warning" role="alert" style="overflow-wrap:anywhere">{{ warning }}</span>
        <span v-else-if="report.results_csv_exists" class="pill pill-success">已生成 results.csv</span>
        <span v-else class="pill pill-warning">尚未聚合</span>
      </div>
    </div>

    <details v-if="(report.results_rows || []).length" class="card">
      <summary>查看逐条结果</summary>
      <div class="card-header"><h3 class="card-title">results.csv 预览</h3><span class="muted small">最多预览 500 行、24 列，完整数据请下载 CSV。</span></div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th v-for="key in resultKeys" :key="key">{{ key }}</th></tr></thead>
          <tbody>
            <tr v-for="(row, idx) in report.results_rows" :key="idx">
              <td v-for="key in resultKeys" :key="key">{{ row[key] }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </details>

    <div v-if="!warning && !loading && !submitting && (report.summary_markdown || report.index_markdown)" class="grid-2">
      <div class="card">
        <div class="card-header"><h3 class="card-title">聚合摘要</h3></div>
        <div v-if="report.summary_markdown" class="markdown-body" v-html="renderMarkdown(report.summary_markdown)"></div>
        <div v-else class="empty">尚未生成聚合摘要。点击“运行聚合任务”。</div>
      </div>
      <div class="card">
        <div class="card-header"><h3 class="card-title">实验索引</h3></div>
        <div v-if="report.index_markdown" class="markdown-body" v-html="renderMarkdown(report.index_markdown)"></div>
        <div v-else class="empty">尚未生成实验索引。</div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { aggregateHasAttempts } from '../utils/roundReview.js'
import { api } from '../api'
import { renderMarkdown } from '../markdown'

const props = defineProps({
  runsDir: { type: String, default: '' },
  experiments: { type: Array, default: () => [] },
  refreshKey: { type: Number, default: 0 },
})
const emit = defineEmits(['job-started', 'toast'])

const report = ref({})
const warning = ref('')
const loading = ref(false)
const submitting = ref(false)
const attemptStatus = ref(null)
const hasAttempts = computed(() => aggregateHasAttempts(attemptStatus.value, props.experiments))
const canRun = computed(() => !!props.runsDir && !loading.value && !submitting.value && hasAttempts.value)
const baselineVariant = ref('')
const variants = computed(() => Array.from(new Set((props.experiments || []).map(e => e.variant).filter(Boolean))))
const resultKeys = computed(() => Object.keys((report.value.results_rows || [])[0] || {}).slice(0, 24))

let reportRequest = 0
let projectRevision = 0

async function load() {
  if (submitting.value) return
  const directory = props.runsDir
  const id = ++reportRequest
  report.value = {}
  warning.value = ''
  attemptStatus.value = null
  loading.value = !!directory
  if (!directory) return
  try {
    const result = await api.getAggregate(directory)
    if (id !== reportRequest || directory !== props.runsDir) return
    if (result.runs_dir !== directory) {
      attemptStatus.value = false
      warning.value = '聚合结果与当前实验空间不符，请刷新结果。'
      return
    }
    attemptStatus.value = result.has_attempts
    // A verified ledger report may still be readable without local execution folders.
    if (attemptStatus.value === false && result.stale) {
      warning.value = '当前空间暂无执行记录。请先执行一次测试，再刷新结果。' + (result.warning || '')
      return
    }
    if (result.stale) {
      warning.value = result.warning || '聚合结果已过期，请重新运行聚合任务。'
    } else if (result.results_csv_exists === true && typeof result.aggregation_id === 'string' && result.aggregation_id.trim()) {
      report.value = result
    } else if (result.results_csv_exists || result.results_rows?.length || result.summary_markdown || result.index_markdown) {
      warning.value = '聚合标识或结果文件缺失，请重新运行聚合任务。'
    }
  } catch (e) {
    if (id !== reportRequest || directory !== props.runsDir) return
    warning.value = e.status === 404 ? '聚合结果已过期或缺失，请重新运行聚合任务。' : '无法读取聚合结果。' + e.message
  } finally {
    if (id === reportRequest) loading.value = false
  }
}

async function run() {
  if (!canRun.value) return
  const directory = props.runsDir
  const revision = projectRevision
  submitting.value = true
  reportRequest++
  loading.value = false
  report.value = {}
  warning.value = ''
  try {
    const job = await api.runAggregate(directory, baselineVariant.value)
    if (revision !== projectRevision || directory !== props.runsDir) return
    if (job.runs_dir !== directory) throw new Error('聚合任务与当前实验空间不符，请核对任务日志。')
    emit('toast', { type: 'success', msg: job.deduplicated ? '已有相同聚合任务在运行。' : `聚合任务已提交：${job.title}` })
    emit('job-started', job)
  } catch (e) {
    if (revision === projectRevision && directory === props.runsDir) warning.value = e.message
  } finally {
    if (revision === projectRevision) submitting.value = false
  }
}

watch([() => props.runsDir, () => props.refreshKey], ([directory], [previous]) => {
  if (directory !== previous) {
    projectRevision++
    submitting.value = false
    baselineVariant.value = ''
  }
  load()
}, { immediate: true })
watch(variants, choices => {
  if (!choices.includes(baselineVariant.value)) baselineVariant.value = ''
})
onBeforeUnmount(() => { reportRequest++; projectRevision++ })
</script>
