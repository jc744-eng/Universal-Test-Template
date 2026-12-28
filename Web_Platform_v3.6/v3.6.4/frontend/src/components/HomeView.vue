<template>
  <div class="home">
    <section class="home-intro" :class="{ populated: hasSpace && experiments.length }" aria-labelledby="home-title">
      <WorkbenchArt v-if="!hasSpace || !experiments.length" />
      <div class="intro-copy">
        <div class="intro-kicker">
          <UiIcon :name="hasSpace ? 'folder' : 'experiment'" />
          {{ hasSpace ? '当前实验空间' : '通用测试工作台' }}
        </div>
        <h1 id="home-title">{{ hasSpace ? (space.title || space.label) : '开始你的第一次测试' }}</h1>
        <div v-if="hasSpace && experiments.length" class="space-counts" data-testid="space-counts">
          <span>实验 <b>{{ experiments.length }}</b></span>
          <span>基线 <b>{{ baselines }}</b></span>
          <span>已执行 <b>{{ executed }}</b></span>
          <span :class="{ attention: problemRuns }">有失败或错误 <b>{{ problemRuns }}</b></span>
        </div>
        <p v-else-if="hasSpace">空间已就绪。在实践 1 选择项目目录、配置模型并生成第一份测试。</p>
        <p v-else>先建一个实验空间，再到实践 1 选择被测项目。测试代码、执行记录和报告会保存在同一空间。</p>
        <div class="home-actions">
          <el-button v-if="!hasSpace && env.server_mode === false" type="primary" size="large" @click="emit('create')">
            <UiIcon name="plus"/>创建实验空间
          </el-button>
          <el-button v-else type="primary" size="large" @click="go('practice-1')">
            <UiIcon :name="draft ? 'new' : 'right'"/>{{ draft ? '继续配置基线' : '进入实践 1' }}
          </el-button>
          <el-button v-if="experiments.length>1" size="large" @click="go('compare')"><UiIcon name="compare"/>对比实验</el-button>
          <el-button size="large" @click="go(experiments.length ? 'experiments' : 'models')">
            <UiIcon :name="experiments.length ? 'report' : 'models'"/>{{ experiments.length ? '查看实验报告' : '配置模型' }}
          </el-button>
        </div>
      </div>
    </section>

    <section aria-labelledby="workflow-title">
      <div class="home-section-title">
        <h2 id="workflow-title">三项测试实践</h2>
        <a href="./guide/" target="_blank" rel="noopener noreferrer">查看实践说明 <UiIcon name="arrow"/></a>
      </div>
      <div class="pathways">
        <button v-for="(action, i) in practices" :key="action.route" class="pathway"
                :class="'pathway-' + (i+1)" @click="go(action.route)">
          <span class="pathway-top">
            <span class="pathway-icon"><UiIcon :name="action.icon"/></span>
            <span class="pathway-number">实践 0{{ i+1 }}</span>
            <UiIcon class="pathway-arrow" name="right"/>
          </span>
          <strong>{{ action.title }}</strong>
          <span class="pathway-detail">{{ action.description }}</span>
        </button>
      </div>
    </section>

    <div class="home-bottom">
      <section v-if="experiments.length" class="home-surface" aria-label="最近实验">
        <div class="home-section-title">
          <h2>最近实验</h2>
          <button class="home-more" @click="go('experiments')">全部记录 <UiIcon name="arrow"/></button>
        </div>
        <div class="home-history">
          <button v-for="run in recent" :key="run.name" class="history-row" @click="emit('open',run.name)">
            <span class="history-marker" :class="{ 'is-failed':run.status==='failed' }"><UiIcon name="report"/></span>
            <span class="history-label">
              <span class="history-title">
                <strong :title="[runLabel(run), groupName(run)].filter(Boolean).join(' · ')">{{ runLabel(run) }}<span v-if="groupName(run)" class="muted small"> · {{ groupName(run) }}</span></strong>
                <span v-if="run.test_version==='reviewed'" class="history-version">{{ executedLabel(run) }}</span>
              </span>
              <small>{{ run.model || '模型未记录' }} · {{ run.framework || run.project_name || '框架未记录' }}</small>
              <small v-for="t in run.mutation_tools || []" :key="t.tool" class="recent-mutation"
                :class="{ 'has-unknown': t.timeout || t.undetermined }">
                {{ t.tool }} · {{ mutationBasis(t) || '未测得有效分母' }}
              </small>
            </span>
            <span v-if="run.test_counts?.total" class="history-count">
              <b :title="scopeLabel(run)">{{ run.test_counts.passed }} / {{ run.test_counts.total }} 通过</b>
              <template v-if="generatedCases(run) != null && run.test_scope !== 'generated_only'"><br>生成用例 {{ generatedCases(run) }} 条</template>
            </span>
            <span v-else class="history-count" aria-label="暂无用例结果">—</span>
            <RunStatus :run="run" :tone="run.status === 'failed' ? 'pill-danger' : run.status === 'finished' ? 'pill-success' : 'pill-muted'" :label="run.status_label" />
            <UiIcon name="arrow"/>
          </button>
        </div>
      </section>
      <section v-else class="home-surface" aria-label="开始前的准备">
        <div class="home-section-title"><h2>开始前的准备</h2></div>
        <button class="setup-row" @click="go('environment')">
          <UiIcon name="pulse"/><span><strong>检查运行环境</strong><small>按项目语言检查运行时、测试框架和覆盖率工具。</small></span><UiIcon name="arrow"/>
        </button>
        <button class="setup-row" @click="go('models')">
          <UiIcon name="models"/><span><strong>接入模型</strong><small>使用本地模型、外部 API 或 AUP 云端算力。</small></span><UiIcon name="arrow"/>
        </button>
        <button class="setup-row" @click="go('practice-1')">
          <UiIcon name="folder"/><span><strong>选择被测项目</strong><small>扫描项目，选定范围后先预检，再决定是否调用模型。</small></span><UiIcon name="arrow"/>
        </button>
      </section>
      <section class="home-surface home-resources" aria-label="工作台状态">
        <div class="home-section-title"><h2>工作台状态</h2><span class="home-version">内核 {{ env.template_version || '…' }}</span></div>
        <button class="status-row" @click="go('models')"><UiIcon name="connect"/>浏览器模型档案<strong>{{ profileCount }} 个</strong><UiIcon name="arrow"/></button>
        <button class="status-row" @click="go('jobs')"><UiIcon name="jobs"/>运行中及排队任务<strong>{{ activeCount }} 个</strong><UiIcon name="arrow"/></button>
        <button class="status-row" @click="go('environment')"><UiIcon name="setup"/>语言工具链<strong>{{ languages.length || '—' }} 类</strong><UiIcon name="arrow"/></button>
        <div class="home-languages" v-if="languages.length">
          <span v-for="language in languages" :key="language.id">{{ language.name }}</span>
        </div>
      </section>
    </div>
  </div>
</template>

<script setup>
import { executedLabel, groupName, runLabel } from '../utils/experimentLabels'
import { computed } from 'vue'
import UiIcon from './UiIcon.vue'
import WorkbenchArt from './WorkbenchArt.vue'
import RunStatus from './RunStatus.vue'
import { loadCustomProfiles, isExampleProfile } from '../utils/modelProfiles'
import { readAupProfiles } from '../utils/aupProfiles'
import { mutationBasis } from '../utils/mutation'
import { generatedCases, scopeLabel } from '../utils/caseCounts'

const props = defineProps({
  env: {type: Object, required: true}, space: Object,
  experiments: { type: Array, default: () => [] },
  activeCount: Number, draft: Boolean, refreshKey: Number,
})
const emit = defineEmits(['navigate', 'create', 'open'])
const go = route => emit('navigate',route)
const hasSpace = computed(() => !!props.space && !props.space.placeholder)
const languages = computed(() => props.env.capability_matrix?.languages || [])
const baselines = computed(()=>props.experiments.filter(e=>e.role_category==='baseline').length)
const executed = computed(()=>props.experiments.filter(e=>e.attempt).length)
const problemRuns = computed(()=>props.experiments.filter(e=>e.test_counts?.failed>0 || e.test_counts?.errors>0).length)
const recent = computed(() => [...props.experiments].sort((a,b) => String(b.created_at||'').localeCompare(String(a.created_at||''))).slice(0,5))
const profileCount = computed(() => {
  void props.refreshKey
  return loadCustomProfiles().filter(p => !isExampleProfile(p)).length + readAupProfiles().length
})
const practices = [
  { route:'practice-1', icon:'checklist', title:'基线测试生成', description:'选择项目和模型，建立基线。' },
  { route:'revision', icon:'revision', title:'改进测试', description:'修正失败的测试，补测遗漏场景。' },
  { route:'practice-3', icon:'tune', title:'多参数优化', description:'沿用基线，调整变量做对照。' },
]
</script>
