<template>
  <div class="app-shell" :class="{ 'drawer-open': menuOpen }" @keydown.esc="closeMenu">
    <div v-if="menuOpen" class="nav-shade" @click="closeMenu"></div>
    <aside id="sidebar" class="sidebar" aria-label="工作台导航">
      <button class="brand" aria-label="返回工作台首页" @click="closeMenu(); switchPage('overview')">
        <svg viewBox="0 0 40 40" width="40" height="40" aria-hidden="true">
          <rect width="40" height="40" rx="12" fill="#466fff"/>
          <path d="M10 10v13q0 8 9 8 9 0 9-8v-3" fill="none" stroke="white" stroke-width="4.4" stroke-linecap="round"/>
          <path d="M16 16l5 5L32 10" stroke="#83f3da" fill="none" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>
        </svg>
        <div>
          <div class="brand-title">通用测试模板</div><div class="brand-sub">Universal Test <span>4.0</span></div>
        </div>
      </button>

      <button ref="closeButton" type="button" class="drawer-toggle close-menu" aria-label="关闭导航" @click="closeMenu"><UiIcon name="close" /></button>
      <nav ref="navList" class="nav-group" @click="menuOpen = false">
        <button class="nav-item" :aria-current="page==='overview'?'page':undefined" :class="{active:page==='overview'}" @click="switchPage('overview')"><UiIcon name="dashboard"/><span>工作台首页</span></button>
        <button class="nav-item" :aria-current="page==='models'?'page':undefined" :class="{active:page==='models'}" @click="switchPage('models')"><UiIcon name="models"/><span>模型管理</span></button>
        <div class="nav-caption">测试实践</div>
        <button class="nav-item" :class="{ active: page === 'practice-1' }" :aria-current="page === 'practice-1' ? 'page' : undefined" @click="switchPage('practice-1')">
          <UiIcon name="new" />
          <span>实践 1 · 基线测试</span>
        </button>
        <button class="nav-item" :class="{ active: page === 'revision' }" :aria-current="page === 'revision' ? 'page' : undefined" @click="openRevision('')">
          <UiIcon name="revision" />
          <span>实践 2 · 改进测试</span>
        </button>
        <button class="nav-item" :class="{ active: page === 'practice-3' }" :aria-current="page === 'practice-3' ? 'page' : undefined" @click="switchPage('practice-3')">
          <UiIcon name="tune" />
          <span>实践 3 · 多参数优化</span>
        </button>
        <div class="nav-caption">实验分析</div>
        <button class="nav-item" :class="{ active: page === 'experiments' }" :aria-current="page === 'experiments' ? 'page' : undefined" @click="goExperimentsList">
          <UiIcon name="experiments" />
          <span>实验与报告</span>
          <span class="nav-badge num">{{ experiments.length }}</span>
        </button>
        <button class="nav-item" :class="{ active: page === 'compare' }" :aria-current="page === 'compare' ? 'page' : undefined" @click="switchPage('compare')">
          <UiIcon name="compare" />
          <span>实验对比</span>
        </button>
        <button class="nav-item" :class="{ active: page === 'aggregate' }" :aria-current="page === 'aggregate' ? 'page' : undefined" @click="switchPage('aggregate')">
          <UiIcon name="aggregate" />
          <span>重复采样与聚合</span>
        </button>
        <div class="nav-caption">运行管理</div>
        <button class="nav-item" :class="{ active: page === 'environment' }" :aria-current="page === 'environment' ? 'page' : undefined" @click="switchPage('environment')">
          <UiIcon name="pulse" /><span>环境监测</span>
        </button>
        <button class="nav-item" :class="{ active: page === 'costs' }" :aria-current="page === 'costs' ? 'page' : undefined" @click="switchPage('costs')">
          <UiIcon name="history" />
          <span>成本分析</span>
        </button>
        <button class="nav-item" :class="{ active: page === 'jobs' }" :aria-current="page === 'jobs' ? 'page' : undefined" @click="switchPage('jobs')">
          <UiIcon name="jobs" />
          <span>实时任务日志</span>
          <span v-if="activeCount" class="nav-badge running num">{{ activeCount }}</span>
        </button>
      </nav>

      <div class="sidebar-footer" :aria-busy="spaceBusy">
        <div class="space-controls">
          <label for="workspace"><UiIcon name="folder" /> 当前实验空间</label>
          <button v-if="env.server_mode === false" class="space-create" aria-label="新建实验空间" :disabled="spaceBusy" @click="showSpaceDialog">＋ 新建空间</button>
        </div>
        <select id="workspace" :disabled="spaceBusy || !presetRunsDirs.length" :value="runsDir" :title="runsDir" class="sidebar-select" @change="pickWorkspace($event.target)">
          <option v-for="p in presetRunsDirs" :key="p.path" :value="p.path">{{ p.label }}</option>
        </select>
        <div class="space-controls" v-if="env.server_mode === false">
          <button class="space-create" :disabled="spaceBusy" @click="showTrash">回收站</button>
          <button v-if="currentSpace?.managed" class="space-create remove-space" :disabled="spaceBusy" @click="changeSpace(currentSpace, 'archive')">删除空间</button>
        </div>
        <div v-if="env.server_mode" class="server-hint">
          服务器模式
          <span v-if="env.auth_required"> · 已启用访问口令</span>
        </div>
        <div v-if="env.server_mode && !env.auth_required" style="margin-top:6px;font-size:11px;color:#f59e0b">
          服务器模式未设置访问口令，请勿暴露到公网。
        </div>
      </div>
    </aside>

    <div class="main" :inert="menuOpen">
      <header class="topbar">
        <button class="drawer-toggle" ref="menuButton" type="button" aria-controls="sidebar" :aria-expanded="menuOpen" aria-label="打开导航" @click="openMenu"><UiIcon name="menu" /></button>
        <div class="topbar-title"><button class="crumb" v-if="page!=='overview'" @click="switchPage('overview')">工作台 <UiIcon name="arrow"/></button>{{ pageTitle }}</div>
        <div class="topbar-right">
          <CloudCountdown compact @open="openAup" />
          <span v-if="currentProjectLabel" class="space-label" :title="runsDir"><UiIcon name="folder" /><span>{{ currentProjectLabel }}</span></span>
          <span v-if="typeof env.server_mode !== 'boolean'" class="pill pill-warning">{{ loadError ? '尚未连接' : '正在连接…' }}</span>
          <span v-else class="pill" :class="env.server_mode ? 'pill-warning' : 'pill-success'">
            {{ env.server_mode ? '服务器模式' : '本地可信模式' }}
          </span>
          <a class="guide-link" href="./guide/" target="_blank" rel="noopener noreferrer" aria-label="打开使用说明（新标签页）"><UiIcon name="guide"/><span>使用说明</span></a>
          <button class="btn btn-sm reload" aria-label="刷新数据" @click="refreshKey++; refreshAll(); cloudTime.sync()"><UiIcon name="refresh" /><span>刷新数据</span></button>
        </div>
      </header>

      <main class="content" :class="'view-' + page">
        <div v-if="loadError" class="alert alert-danger" role="alert">{{ loadError }} <button class="btn btn-sm" @click="refreshAll">重新连接</button></div>
        <HomeView v-if="page === 'overview'" :space="currentSpace" :experiments="experiments" :env="env"
          :active-count="activeCount" :draft="hasDraft" :refresh-key="refreshKey"
          @navigate="handleNavigate" @create="showSpaceDialog" @open="openExperiment"/>
        <KeepAlive :key="'baseline-' + baselineSession">
          <BaselinePage v-if="page === 'practice-1'" :runs-dir="runsDir" :env="env"
            :experiment-id="experimentId" @new-experiment="newExperiment"
            @draft="hasDraft = $event" @busy="baselineBusy = $event"
            :experiments="experiments" @job-started="openJob" @toast="showToast" @navigate="handleNavigate" />
        </KeepAlive>
        <KeepAlive :key="'derived-' + practiceSession">
          <OptimizationPage v-if="page === 'practice-3'" :runs-dir="runsDir" :env="env"
            :experiments="experiments" @job-started="openJob" @toast="showToast" @navigate="handleNavigate" />
          <RevisionView v-else-if="page === 'revision'" :runs-dir="runsDir" :experiments="experiments" :env="env"
            :preselect-exp="repairTargetExp" @job-started="openJob" @toast="showToast" />
        </KeepAlive>
        <ExperimentsView v-if="page === 'experiments'" ref="expViewRef" :runs-dir="runsDir" :refresh-key="refreshKey" :review-drafts="reviewDrafts"
          :experiments="experiments" :env="env" :open-name="pendingOpen" :open-attempt="pendingAttempt" :after-delete="afterDelete"
          @opened="pendingOpen = ''" @organized="applyOrganization" @refresh="refreshAll" @job-started="openJob" @new-experiment="newExperiment"
          @jump-repair="openRevision" @go-compare="openCompare" @toast="showToast" />
        <CompareView v-else-if="page === 'compare'" :runs-dir="runsDir" :experiments="experiments"
          :initial-selection="compareSelection" :linked-report="comparisonReport" @open-report="openExperiment" @refresh="refreshRuns" @toast="showToast" />
        <AggregateView v-else-if="page === 'aggregate'" :runs-dir="runsDir" :experiments="experiments" :refresh-key="refreshKey"
          @job-started="openJob" @toast="showToast" />
        <JobsView v-else-if="page === 'jobs'" :jobs="jobs" :project-jobs="projectJobs"
          :project-label="currentProjectLabel" :runs-dir="runsDir" :experiments="experiments" :initial-job-id="selectedJobId"
          @refresh="refreshAll" @open-experiment="openExperiment" @toast="showToast" />
        <!-- Loading the initial directory must not remount an active AUP connection.
             The session changes only when leaving an existing workspace. -->
        <ModelManagerView v-else-if="page === 'models'" :key="'models-' + practiceSession" :desktop="env.server_mode === false" :runs-dir="runsDir" :experiments="experiments" :cloud-request="cloudRequest" @refresh="refreshRuns" @navigate="handleNavigate" />
        <EnvironmentHealth v-else-if="page === 'environment'" :refresh-key="refreshKey" />
        <CostAnalysis v-else-if="page === 'costs'" />
      </main>
    </div>

    <el-dialog v-model="spaceOpen" title="新建实验空间" width="min(500px, 94vw)" align-center append-to-body
      :close-on-click-modal="false" :show-close="!spaceBusy" :close-on-press-escape="!spaceBusy">
      <form class="field" id="create-space" @submit.prevent="createSpace"><label for="space-name">空间名称</label>
        <input class="input" id="space-name" maxlength="48" v-model.trim="spaceName" placeholder="例如 回归测试第二轮" :disabled="spaceBusy" aria-describedby="space-hint" @input="spaceError=''" />
      </form>
      <p class="field-hint" id="space-hint">空间名也是本机文件夹名。首次提交时绑定实践 1 所选的项目。</p>
      <div v-if="spaceError" role="alert" class="alert alert-danger">{{ spaceError }}</div>
      <template #footer>
        <button class="btn" :disabled="spaceBusy" @click="spaceOpen=false">取消</button>
        <button class="btn btn-primary" form="create-space" type="submit" :disabled="!spaceName || spaceBusy">创建并切换</button>
      </template>
    </el-dialog>
    <el-dialog v-model="trashOpen" title="实验空间回收站" width="min(480px, 94vw)" align-center append-to-body>
      <p class="field-hint trash-hint">「恢复」将空间放回列表。「删除」将整个空间及其报告移到系统回收站。</p>
      <p v-if="trashItems.length && !systemTrash" class="alert alert-warning small" role="status">
        {{ systemTrash === false ? '此环境无法使用系统回收站，仍可恢复空间。' : '当前服务尚未启用删除。请等任务结束、云端停机核账后再重启工作台。' }}
      </p>
      <div v-if="trashReceipt" class="alert alert-success small text-break" role="status">
        已将「{{ trashReceipt.title }}」移到系统回收站。需要找回时，先在系统回收站还原文件夹
        <code>{{ trashReceipt.folder }}</code>，再重新打开本窗口点「恢复」。
      </div>
      <div v-if="!trashItems.length" class="empty">回收站为空</div>
      <div class="list-row trash-row" v-for="space in trashItems" :key="space.path">
        <span class="text-break trash-name">{{ space.label }}
          <small v-if="systemTrash && !space.archive_version" class="muted">归档标记异常，已禁止删除。</small>
        </span>
        <div class="trash-actions">
          <button class="btn btn-sm btn-danger" :disabled="spaceBusy || !systemTrash || !space.archive_version"
            :title="'将「' + space.title + '」移至系统回收站'" @click="changeSpace(space,'delete')">删除</button>
          <button class="btn btn-sm" :disabled="spaceBusy" @click="changeSpace(space,'restore')">恢复</button>
        </div>
      </div>
      <div v-if="spaceError" role="alert" class="alert alert-danger">{{ spaceError }}</div>
    </el-dialog>
    <div v-if="toast.msg" class="toast" role="status" :class="toast.type">{{ toast.msg }}</div>
  </div>
</template>

<script setup>
import { computed, defineAsyncComponent, h, nextTick, onBeforeUnmount, onMounted, provide, reactive, ref, watch } from 'vue'
import { groupContext } from './utils/experimentLabels'
import { jobWorkspace, workspaceKey } from './utils/workspace'
import UiIcon from './components/UiIcon.vue'
import { api } from './api'
import HomeView from './components/HomeView.vue'
import CloudCountdown from './components/CloudCountdown.vue'
import { provideCloudTime } from './useCloudTime'

function view(loader) {
  return defineAsyncComponent({
    loader,
    delay: 160,
    loadingComponent: () => h('div', { class: 'card muted', role: 'status' }, '正在加载页面…'),
    errorComponent: () => h('div', { class: 'alert alert-danger', role: 'alert' },
      '页面资源未加载。请检查工作台是否已启动，保存未提交的修改后再刷新页面。'),
  })
}
const BaselinePage = view(() => import('./components/BaselinePage.vue'))
const OptimizationPage = view(() => import('./components/OptimizationPage.vue'))
const RevisionView = view(() => import('./components/RevisionView.vue'))
const ExperimentsView = view(() => import('./components/ExperimentsView.vue'))
const CompareView = view(() => import('./components/CompareView.vue'))
const AggregateView = view(() => import('./components/AggregateView.vue'))
const JobsView = view(() => import('./components/JobsView.vue'))
const ModelManagerView = view(() => import('./components/ModelManagerView.vue'))
const EnvironmentHealth = view(() => import('./components/EnvironmentHealth.vue'))
const CostAnalysis = view(() => import('./components/CostAnalysis.vue'))

// Only page names enter browser history. Workspace paths, form values and credentials stay out.
const routes = new Map([
  ['overview', '#/overview'],
  ['practice-1', '#/practice-1'], ['revision', '#/practice-2'],
  ['practice-3', '#/practice-3'], ['experiments', '#/experiments'], ['compare', '#/compare'],
  ['environment', '#/environment'], ['aggregate', '#/aggregate'], ['models', '#/models'], ['costs', '#/costs'], ['jobs', '#/jobs'],
])
function currentRoute() {
  return [...routes].find(([, hash]) => hash === window.location.hash)?.[0] || 'overview'
}
const page = ref(currentRoute())
const cloudRequest = ref(0)
function openAup() {
  cloudRequest.value++
  switchPage('models')
  window.scrollTo(0, 0)
}
function restoreRoute() {
  const next = currentRoute()
  if (next === page.value) return
  if (next === 'revision') repairTargetExp.value = ''
  if (next === 'compare') compareSelection.value = []
  if (next === 'experiments') pendingOpen.value = ''
  if (next === 'jobs') selectedJobId.value = ''
  switchPage(next)
}
onMounted(() => window.addEventListener('hashchange', restoreRoute))
onBeforeUnmount(() => window.removeEventListener('hashchange', restoreRoute))
const menuOpen = ref(false)
const navList = ref(null)
let navSize
// Keep the selected page visible when the user follows a link or resizes.
// Scroll only the navigation list, never the report or the page itself.
function showActivePage() {
  const nav = navList.value
  const current = nav?.querySelector('[aria-current="page"]')
  if (!current || nav.scrollHeight <= nav.clientHeight) return
  const frame = nav.getBoundingClientRect()
  const item = current.getBoundingClientRect()
  if (item.bottom > frame.bottom) nav.scrollTop += Math.ceil(item.bottom - frame.bottom)
  else if (item.top < frame.top) nav.scrollTop -= Math.ceil(frame.top - item.top)
}
onMounted(() => {
  navSize = new ResizeObserver(showActivePage)
  navSize.observe(navList.value)
})
onBeforeUnmount(() => navSize?.disconnect())
watch(page, showActivePage, { flush: 'post' })
const menuButton = ref(null)
const closeButton = ref(null)
const compact = window.matchMedia('(max-width: 880px)')
function openMenu() {
  menuOpen.value = true
  nextTick(() => {
    closeButton.value?.focus()
    showActivePage()
  })
}
function closeMenu() {
  if (!menuOpen.value) return
  menuOpen.value = false
  nextTick(() => menuButton.value?.focus())
}
function resetMenu() { menuOpen.value = false }
onMounted(() => compact.addEventListener('change', resetMenu))
onBeforeUnmount(() => compact.removeEventListener('change', resetMenu))
watch(page, next => {
  if (next !== 'compare' && comparisonReport.value) {
    comparisonReport.value = null
    compareSelection.value = []
  }
  if (next !== 'models') cloudRequest.value = 0
  const hash = routes.get(next)
  if (hash !== undefined && currentRoute() !== next) {
    history.pushState(null, '', window.location.pathname + window.location.search + hash)
  }
  resetMenu()
  window.scrollTo(0, 0)
})
const runsDir = ref('')
// Unsaved test sources stay in this tab's memory, scoped to their space and experiment.
const reviewDrafts = reactive(new Map())
function warnBeforeClosing(event) {
  if (!reviewDrafts.size) return
  event.preventDefault()
  event.returnValue = true
}
watch(() => reviewDrafts.size > 0, dirty => {
  if (dirty) window.addEventListener('beforeunload',warnBeforeClosing)
  else window.removeEventListener('beforeunload',warnBeforeClosing)
})
onBeforeUnmount(() => window.removeEventListener('beforeunload',warnBeforeClosing))
const env = ref({})
const cloudTime = provideCloudTime(() => env.value.server_mode === false)
watch(page, cloudTime.sync)
const experiments = ref([])
const preferredGroup = ref(null)
provide(groupContext, preferredGroup)
const jobs = ref([])
const selectedJobId = ref('')
const repairTargetExp = ref('')
const compareSelection = ref([])
const comparisonReport = ref(null)
const pendingOpen = ref('')
const pendingAttempt = ref('')
const expViewRef = ref(null)
const refreshKey = ref(0)
// Creating a space from the sidebar while editing preserves the practice 1 form.
let keepBaseline = false
const practiceSession = ref(0)
const baselineSession = ref(0), hasDraft = ref(false)
const experimentId = ref(0), baselineBusy = ref(false)
const spaceOpen = ref(false), spaceBusy = ref(false)
const spaceName = ref(''), spaceError = ref('')
const trashOpen = ref(false), trashItems = ref([])
const systemTrash = ref(null), trashReceipt = ref(null)

const toast = reactive({ type: '', msg: '' })
let toastTimer = null
let pollTimer = null

const presetRunsDirs = computed(() =>
  Array.isArray(env.value.preset_runs_dirs) ? env.value.preset_runs_dirs.filter(s => s && typeof s.path === 'string') : [])
const currentSpace = computed(() => presetRunsDirs.value.find(p => p.path === runsDir.value))
const projectJobs = computed(() => {
  const cur = workspaceKey(runsDir.value)
  if (!cur || currentSpace.value?.placeholder) return []
  // Different workspaces can have identically named experiments. Jobs
  // without an unambiguous destination are still available under "all".
  return jobs.value.filter(j => workspaceKey(jobWorkspace(j)) === cur)
})
const activeCount = computed(() => projectJobs.value.filter(j =>
  ['running', 'queued', 'cancelling'].includes(j.status)).length)
const currentProjectLabel = computed(() => {
  const hit = presetRunsDirs.value.find(p => p.path === runsDir.value)
  return hit && !hit.placeholder ? hit.label : ''
})

const pageTitle = computed(() => ({
  overview: '工作台首页',
  environment: '环境监测',
  'practice-1': '实践 1 · 基线测试生成',
  'practice-3': '实践 3 · 多参数优化',
  revision: '实践 2 · 改进测试',
  experiments: '实验与报告',
  compare: '实验对比与导出',
  aggregate: '重复采样与跨实验聚合',
  jobs: '实时任务与日志',
  models: '模型管理',
  costs: '成本分析',
}[page.value] || ''))

watch(pageTitle, title => {
  document.title = title + ' · Universal Test'
}, { immediate: true })

function showToast({ type = '', msg = '' }) {
  toast.type = type
  toast.msg = msg
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => { toast.msg = '' }, 5000)
}

function switchPage(target) {
  page.value = target
  refreshAll()
}

function openRevision(expName = '') {
  repairTargetExp.value = expName
  page.value = 'revision'
  refreshRuns()
}

function openCompare(names = [], link = null) {
  comparisonReport.value = link
  compareSelection.value = link?.sameExperiment ? [] : names
  page.value = 'compare'
  refreshRuns()
}

function goExperimentsList() {
  page.value = 'experiments'
  nextTick(() => expViewRef.value?.clearDetail?.())
  refreshAll()
}

function handleNavigate(target) {
  if (['cloud-models','workspace','dashboard'].includes(target)) switchPage('models')
  else if (target === 'new-p1') switchPage('practice-1')
  else if (target === 'new-p3') switchPage('practice-3')
  else if (target === 'revision') openRevision('')
  else if (target === 'compare') openCompare([])
  else if (target === 'new') switchPage('practice-1')
  else if (routes.has(target)) page.value = target
}

async function openJob(jobOrId) {
  const jobId = typeof jobOrId === 'string' ? jobOrId : jobOrId?.id
  const targetRunsDir = jobWorkspace(jobOrId)
  if (targetRunsDir && targetRunsDir !== runsDir.value) runsDir.value = targetRunsDir
  // An older poll can still be in flight. Keep the submitted row selectable
  // while the first post-submission list request and run refresh complete.
  jobsRequest++
  if (jobId && typeof jobOrId === 'object') {
    jobs.value = [jobOrId, ...jobs.value.filter(job => job.id !== jobId)]
    prevJobStatus[jobId] = jobOrId.status
  }
  selectedJobId.value = jobId || ''
  page.value = 'jobs'
  await refreshAll()
}

async function openExperiment(expName, expRunsDir = '', attempt = '') {
  if (expRunsDir) {
    const key = workspaceKey(expRunsDir)
    const matches = presetRunsDirs.value.filter(p => !p.placeholder && key && workspaceKey(p.path) === key)
    if (matches.length !== 1) {
      showToast({ type: 'warning', msg: '找不到唯一的关联空间。请先刷新数据或恢复原空间。' })
      return
    }
    if (!confirmWorkspaceExit(matches[0].path)) return
    runsDir.value = matches[0].path
  }
  pendingOpen.value = expName || ''
  pendingAttempt.value = attempt
  page.value = 'experiments'
  await refreshAll()
}

function confirmWorkspaceExit(directory) {
  if (!hasDraft.value || !runsDir.value || directory === runsDir.value) return true
  return window.confirm('切换实验空间将清空实践 1 未提交的内容。已保存的实验不受影响。\n\n确定切换吗？取消可留在当前空间。')
}

function pickWorkspace(picker) {
  const directory = picker.value
  if (!confirmWorkspaceExit(directory)) {
    picker.value = runsDir.value
    return
  }
  return selectSpace(directory)
}

async function selectSpace(directory, preserveForm = false) {
  if (directory === runsDir.value) return
  if (!presetRunsDirs.value.some(p => p.path === directory)) return
  keepBaseline = preserveForm
  try { runsDir.value = directory } finally { keepBaseline = false }
  expViewRef.value?.clearDetail?.()
  await refreshRuns()
}

function newExperiment() {
  if (baselineBusy.value) {
    showToast({ type: 'warning', msg: '请等实践 1 当前操作完成后再新建实验。' })
    return
  }
  if ((page.value === 'practice-1' || hasDraft.value) && !window.confirm(
    '在当前空间新建实验？\n\n保留项目、扫描结果和所选模型。清空本轮测试范围、需求和手动参数，已保存的实验不受影响。'
  )) return
  hasDraft.value = false
  experimentId.value++
  pendingOpen.value = ''
  if (page.value !== 'practice-1') switchPage('practice-1')
}

function showSpaceDialog() {
  if (spaceBusy.value) return
  resetMenu()
  spaceName.value = spaceError.value = ''
  spaceOpen.value = true
}

async function createSpace() {
  if (!spaceName.value || spaceBusy.value) return
  if (page.value !== 'practice-1' && !confirmWorkspaceExit()) return
  spaceError.value = ''
  spaceBusy.value = true
  try {
    const result = await api.createWorkspace(spaceName.value)
    const space = result.workspace
    envRequest++
    env.value = { ...env.value, preset_runs_dirs: [space, ...presetRunsDirs.value] }
    await selectSpace(space.path, page.value === 'practice-1')
    spaceOpen.value = false
    switchPage('practice-1')
    showToast({ type: 'success', msg: '已切换至 ' + space.title })
  } catch (e) { spaceError.value = e.message }
  finally { spaceBusy.value = false }
}

async function showTrash() {
  if (spaceBusy.value) return
  resetMenu()
  spaceError.value = ''
  spaceBusy.value = true
  trashReceipt.value = null
  try {
    const listing = await api.workspaceTrash()
    trashItems.value = listing.items
    systemTrash.value = listing.system_trash
    trashOpen.value = true
  } catch (e) { showToast({type:'error', msg:e.message}) }
  finally { spaceBusy.value = false }
}

async function changeSpace(space, action) {
  if (spaceBusy.value) return
  const removing = action === 'archive'
  const recycling = action === 'delete'
  if (removing && !window.confirm('将「' + space.title + '」和其中的 ' + space.count +
    ' 条实验移至工作台回收站？\n可恢复实验和报告。被测项目源码不受影响。' +
    (hasDraft.value ? '\n实践 1 未提交的内容将被清空。' : ''))) return
  if (recycling && (!systemTrash.value || !space.archive_version || !window.confirm(
    '将「' + space.title + '」移到系统回收站？\n\n整个空间文件夹（含 ' + space.count +
    ' 条实验和相关报告）将一起移走。\n文件夹名为 ' + space.project +
    '。\n\n如需找回，先在系统回收站还原文件夹，再回到这里点「恢复」。'))) return
  spaceBusy.value = true
  spaceError.value = ''
  trashReceipt.value = null
  try {
    const result = await api.changeWorkspace(space, action)
    if (recycling) {
      if (!result.recycled) throw new Error('未能确认移动结果，请重新打开回收站核对。')
      trashReceipt.value = { title: space.title, folder: result.folder }
    }
    trashItems.value = trashItems.value.filter(p => p.path !== space.path)
    if (recycling) return
    if (removing) {
      pendingOpen.value = repairTargetExp.value = selectedJobId.value = ''
      expViewRef.value?.clearDetail?.()
      page.value = 'experiments'
    }
    await refreshAll()
    showToast({type:'success',msg:removing ? '空间已移至回收站' : '已恢复空间 ' + space.title})
  } catch (e) {
    spaceError.value = e.message
    showToast({type:'error',msg:e.message})
  } finally { spaceBusy.value = false }
}

let envRequest = 0
async function refreshEnv() {
  const seq = ++envRequest
  try {
    const updated = await api.getEnv()
    if (seq !== envRequest) return
    if (typeof updated?.server_mode !== 'boolean') throw new Error('工作台模式未确认，请重新连接。')
    const presets = updated.preset_runs_dirs
    if (presets !== undefined && (!Array.isArray(presets) || presets.some(p => !workspaceKey(p?.path)))) {
      throw new Error('实验空间列表无效，请重新连接。')
    }
    env.value = updated
  } catch (error) {
    if (seq !== envRequest) return
    // Preserve the active draft and selected directory for reconnection,
    // but never allow a new submission on the previous mode's authority.
    env.value = { ...env.value, server_mode: undefined }
    loadError.value = '暂时连不上工作台。请确认本机服务仍在运行。'
    throw error
  }
  const list = presetRunsDirs.value
  if (!runsDir.value) {
    try {
      const saved = sessionStorage.getItem('utt.currentWorkspace')
      if (list.some(p => p.path === saved)) runsDir.value = saved
    } catch {}
  }
  if (list.length && (!runsDir.value || !list.some(p => p.path === runsDir.value))) {
    runsDir.value = list[0].path
  }
}

// The list also supplies baseline choices. Invalidate it on every project change,
// including navigation from a job, even if we switch straight back.
let runsRequest = 0
watch(runsDir, (directory, previous) => {
  preferredGroup.value = null
  try { sessionStorage.setItem('utt.currentWorkspace', directory) } catch {}
  if (previous) {
    practiceSession.value++
    selectedJobId.value = ''
    if (!keepBaseline) {
      baselineSession.value++
      baselineBusy.value = false
      hasDraft.value = false
    }
    repairTargetExp.value = ''
  }
  runsRequest++
  experiments.value = []
  compareSelection.value = []
  comparisonReport.value = null
}, { flush: 'sync' })

function applyOrganization({ directory, items, saved }) {
  if (directory !== runsDir.value || !saved?.versions || !saved.changes) return
  // A list requested before the save must not replace its committed version.
  runsRequest++
  const previous = new Map(items.map(item => [item.name, item.version]))
  const versions = new Map(Object.entries(saved.versions))
  experiments.value = experiments.value.map(row => {
    if (!versions.has(row.name) || !row.organization ||
        previous.get(row.name) !== row.organization.version) return row
    const organization = { ...row.organization, ...saved.changes, version: versions.get(row.name) }
    return { ...row, organization }
  })
}

async function refreshRuns() {
  const directory = runsDir.value
  const id = ++runsRequest
  if (!directory || currentSpace.value?.placeholder) return
  try {
    const res = await api.listRuns(directory)
    if (id !== runsRequest || directory !== runsDir.value) return
    if (res.runs_dir !== directory) throw new Error('实验列表与当前实验空间不符，请刷新数据。')
    experiments.value = res.experiments || []
    if (res.organization_error) showToast({ type: 'error', msg: res.organization_error })
  } catch (e) {
    if (id !== runsRequest || directory !== runsDir.value) return
    experiments.value = []
    showToast({ type: 'error', msg: e.message })
  }
}

let prevJobStatus = {}
let jobsRequest = 0

async function refreshJobs() {
  const request = ++jobsRequest
  try {
    const res = await api.listJobs()
    if (request !== jobsRequest) return
    const list = res.jobs || []
    let completedAny = false
    for (const j of list) {
      const prev = prevJobStatus[j.id]
      if (['running', 'queued', 'cancelling'].includes(prev) && ['succeeded', 'failed', 'cancelled', 'timed_out'].includes(j.status)) {
        completedAny = true
        const label = { succeeded: '任务已完成', failed: '任务失败', cancelled: '任务已取消', timed_out: '任务执行超时' }[j.status]
        showToast({ type: j.status === 'succeeded' ? 'success' : (j.status === 'failed' || j.status === 'timed_out' ? 'error' : ''), msg: `${label}：${j.title}` })
      }
      prevJobStatus[j.id] = j.status
    }
    jobs.value = list
    if (completedAny) {
      await Promise.all([refreshEnv(), refreshRuns()])
      refreshKey.value += 1
    }
  } catch {
    // ignore polling errors
  }
}

const loadError = ref('')
function afterDelete(directory, notice) {
  // A failed move can revoke an old report too. Handle both outcomes here,
  // even if the user has already navigated away from the experiment page.
  if (directory !== runsDir.value) return
  showToast(notice)
  refreshKey.value++
  refreshAll()
}
// Only the latest refresh can publish the connection state. A late failure
// must not replace a successful reconnect, or hide a more recent outage.
let refreshRequest = 0
async function refreshAll() {
  const request = ++refreshRequest
  try {
    await refreshEnv()
    if (request !== refreshRequest) return
    await Promise.all([refreshRuns(), refreshJobs()])
    if (request === refreshRequest) loadError.value = ''
  } catch {
    if (request === refreshRequest) loadError.value = '暂时连不上工作台。请确认本机服务仍在运行。'
  }
}

onMounted(async () => {
  await refreshAll()
  pollTimer = setInterval(refreshJobs, 3000)
  window.addEventListener('utt-toast', onWindowToast)
})
onBeforeUnmount(() => {
  clearInterval(pollTimer)
  window.removeEventListener('utt-toast', onWindowToast)
})
function onWindowToast(event) {
  showToast(event.detail || {})
}
</script>
<style scoped>
.space-controls { display:flex; align-items:center; justify-content:space-between; margin-bottom:6px; }
.space-controls label { margin:0; }
.space-create { background:transparent; border:none; color:#4f46e5; font-size:12px; padding:4px; cursor:pointer; }
.space-create:disabled, .sidebar-select:disabled { opacity:.55; cursor:wait; }
.space-create:not(:disabled):hover { background:#eef2ff; border-radius:5px; }
.space-create.remove-space { color:#b42318; }
.trash-hint { margin:0 0 12px; line-height:1.65; }
.trash-row { gap:8px; padding-inline:4px; }
.trash-name { min-width:0; overflow-wrap:anywhere; }
.trash-name small { display:block; }
.trash-actions { display:flex; flex-shrink:0; gap:8px; }
</style>
